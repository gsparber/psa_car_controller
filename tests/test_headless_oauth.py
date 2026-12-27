import json
import shutil
import subprocess
import time
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from psa_car_controller.psa.setup import headless_oauth
from psa_car_controller.psa.setup.headless_oauth import (AUTHORIZE_SELECTORS, EMAIL_SELECTOR, LOGIN_TIMEOUT_S,
                                                         SESSION_EXPIRED_MESSAGE, FormException, HeadlessOAuthError,
                                                         LoginServerUnavailable, OAuthFlowError, OAuthTimeout,
                                                         get_code, parse_op_error, server_error)

ERROR_PAGE = "https://idpcvs.opel.com/am/OPErrorPage.php"
SCHEME = "mymop"


class PlaywrightTimeout(Exception):
    pass


class FakePage:
    """Page with the given visible selectors and form errors."""

    def __init__(self, url="https://idpcvs.opel.com/am/oauth2/authorize", visible=(), form_errors=()):
        self.url = url
        self.visible = set(visible)
        self.form_errors = list(form_errors)
        self.clicked = []
        self.listeners = {}

    def on(self, event, handler):
        self.listeners[event] = handler

    def request(self, url):
        self.listeners["request"](SimpleNamespace(url=url))

    def is_visible(self, selector):
        return selector in self.visible

    def click(self, selector):
        self.clicked.append(selector)

    def locator(self, _):
        return SimpleNamespace(all_inner_texts=lambda: self.form_errors)


def in_the_future():
    return time.time() + 5


class TestParseOpError(unittest.TestCase):
    def test_plus_becomes_space(self):
        self.assertEqual("Something went wrong",
                         parse_op_error(f"{ERROR_PAGE}?code=500&message=Something+went+wrong"))

    def test_percent_encoding_is_decoded(self):
        self.assertEqual("Bad request", parse_op_error(f"{ERROR_PAGE}?message=Bad%20request"))

    def test_expired_context_asks_to_retry(self):
        self.assertEqual(SESSION_EXPIRED_MESSAGE,
                         parse_op_error(f"{ERROR_PAGE}?code=400&message=contextId+has+EXPIRED"))

    def test_took_too_long_asks_to_retry(self):
        self.assertEqual(SESSION_EXPIRED_MESSAGE,
                         parse_op_error(f"{ERROR_PAGE}?message=The+login+took+too+long"))

    def test_only_a_code(self):
        self.assertEqual("Stellantis reported error 500", parse_op_error(f"{ERROR_PAGE}?code=500"))

    def test_nothing_in_the_query(self):
        self.assertEqual("Stellantis reported an unknown error", parse_op_error(ERROR_PAGE))

    def test_other_pages_are_no_error(self):
        self.assertIsNone(parse_op_error("https://id-dcr.opel.com/index/authorize-consentments?code=1&message=x"))

    def test_page_named_in_a_parameter_is_no_error(self):
        self.assertIsNone(parse_op_error(f"https://idpcvs.opel.com/am/login?next={ERROR_PAGE}&message=x"))


class TestSelectors(unittest.TestCase):
    def test_dcr_consent_button_comes_first(self):
        self.assertEqual('#consentbutton', AUTHORIZE_SELECTORS[0])


class TestGetCode(unittest.TestCase):
    def test_error_page_in_a_request_is_raised(self):
        page = FakePage()
        page.is_visible = lambda _: page.request(f"{ERROR_PAGE}?message=Access+denied")
        with self.assertRaisesRegex(OAuthFlowError, "^Access denied$"), patch("time.sleep"):
            get_code(page, SCHEME, "a@b.c", "pw", in_the_future())

    def test_already_on_the_error_page(self):
        page = FakePage(url=f"{ERROR_PAGE}?message=expired")
        with self.assertRaises(OAuthFlowError) as raised:
            get_code(page, SCHEME, "a@b.c", "pw", in_the_future())
        self.assertEqual(SESSION_EXPIRED_MESSAGE, str(raised.exception))

    def test_redirect_on_a_dcr_host_returns_the_code(self):
        page = FakePage(url="https://id-dcr.opel.com/index/authorize-consentments", visible=['#consentbutton'])
        page.click = lambda selector: page.request(f"{SCHEME}://oauth2redirect/de?code=the-code")
        with patch("time.sleep"):
            self.assertEqual("the-code", get_code(page, SCHEME, "a@b.c", "pw", in_the_future()))

    def test_oauth_code_is_not_taken_for_an_error_code(self):
        page = FakePage()
        page.is_visible = lambda _: page.request(f"{SCHEME}://oauth2redirect/de?message=expired&code=the-code")
        with patch("time.sleep"):
            self.assertEqual("the-code", get_code(page, SCHEME, "a@b.c", "pw", in_the_future()))

    def test_form_error_does_not_wait_for_the_deadline(self):
        page = FakePage(visible=[EMAIL_SELECTOR], form_errors=["Invalid login or password"])
        with patch.object(headless_oauth, "_fill_credentials"), patch("time.sleep"):
            with self.assertRaisesRegex(FormException, "Invalid login or password"):
                get_code(page, SCHEME, "a@b.c", "pw", time.time() + 3600)

    def test_server_error_of_a_page_ends_at_once(self):
        errors = [(502, "https://idpcvs.opel.com/am/UI/Login")]
        with self.assertRaises(LoginServerUnavailable) as raised, patch("time.sleep") as sleep:
            get_code(FakePage(), SCHEME, "a@b.c", "pw", time.time() + 3600, server_errors=errors)
        sleep.assert_not_called()
        self.assertIn("HTTP 502", str(raised.exception))
        self.assertIn("idpcvs.opel.com", str(raised.exception))

    def test_timeout_names_the_limit(self):
        with self.assertRaisesRegex(OAuthTimeout, f"within {LOGIN_TIMEOUT_S}s"):
            get_code(FakePage(), SCHEME, "a@b.c", "pw", time.time() - 1)


class TestFillCredentials(unittest.TestCase):
    def test_slow_page_after_submit_is_no_failure(self):
        page = MagicMock()
        page.locator.return_value.wait_for.side_effect = PlaywrightTimeout()
        with patch.object(headless_oauth, "playwright_sync", SimpleNamespace(TimeoutError=PlaywrightTimeout)):
            headless_oauth._fill_credentials(page, "a@b.c", "pw")  # pylint: disable=protected-access
        page.locator.return_value.click.assert_called_once()


class TestRunHeadlessOauth(unittest.TestCase):
    def run_flow(self, page, get_code_mock=None):
        playwright = MagicMock(TimeoutError=PlaywrightTimeout)
        browser = playwright.sync_playwright.return_value.__enter__.return_value.chromium.launch.return_value
        browser.new_context.return_value.new_page.return_value = page
        with patch.object(headless_oauth, "playwright_sync", playwright):
            if get_code_mock:
                with patch.object(headless_oauth, "get_code", get_code_mock):
                    return headless_oauth._run_headless_oauth(  # pylint: disable=protected-access
                        "https://auth", "a@b.c", "pw", SCHEME)
            return headless_oauth._run_headless_oauth(  # pylint: disable=protected-access
                "https://auth", "a@b.c", "pw", SCHEME)

    def test_error_page_message_reaches_the_user(self):
        page = MagicMock(url=f"{ERROR_PAGE}?message=Access+denied")
        page.locator.return_value.all_inner_texts.return_value = []
        page.screenshot.return_value = b""
        page.content.return_value = "<html/>"
        with self.assertRaisesRegex(HeadlessOAuthError, "Access denied"):
            self.run_flow(page)

    def outage_page(self, status=503):
        page = MagicMock()
        page.goto.return_value = SimpleNamespace(
            status=status, url="https://idpcvs.opel.com/am/oauth2/authorize?client_id=x&state=secret-state")
        return page

    def test_server_error_of_the_authorize_page_ends_at_once(self):
        get_code_mock = MagicMock(return_value="the-code")
        with self.assertRaises(LoginServerUnavailable) as raised:
            self.run_flow(self.outage_page(), get_code_mock)
        get_code_mock.assert_not_called()
        message = str(raised.exception)
        self.assertIn("PSA can't be reached", message)
        self.assertIn("HTTP 503", message)
        self.assertIn("try again later", message)
        self.assertNotIn("secret-state", message)
        self.assertNotIn("never appeared", message)

    def test_a_later_attempt_works_normally(self):
        with self.assertRaises(LoginServerUnavailable):
            self.run_flow(self.outage_page(), MagicMock())
        self.assertEqual("the-code", self.run_flow(self.outage_page(200), MagicMock(return_value="the-code")))

    def test_server_errors_of_images_or_frames_dont_count(self):
        def response(status, navigation=True, parent=None):
            request = SimpleNamespace(is_navigation_request=lambda: navigation)
            return SimpleNamespace(status=status, request=request, frame=SimpleNamespace(parent_frame=parent))
        self.assertTrue(server_error(response(503)))
        self.assertFalse(server_error(response(404)))
        self.assertFalse(server_error(response(503, navigation=False)))
        self.assertFalse(server_error(response(503, parent=object())))
        self.assertFalse(server_error(object()))

    def test_whole_flow_gets_the_full_budget(self):
        get_code_mock = MagicMock(return_value="the-code")
        started = time.time()
        self.assertEqual("the-code", self.run_flow(MagicMock(), get_code_mock))
        deadline = get_code_mock.call_args.args[-1]
        self.assertEqual(180, LOGIN_TIMEOUT_S)
        self.assertAlmostEqual(started + LOGIN_TIMEOUT_S, deadline, delta=5)


if __name__ == "__main__":
    unittest.main()


@unittest.skipUnless(shutil.which("node"), "needs node")
class TestRequireJsTimeout(unittest.TestCase):
    """A slow machine took more than the 7 s of RequireJS on the ForgeRock pages, which then stayed blank."""

    @staticmethod
    def require_after(path, page_script):
        script = (f"globalThis.window = globalThis; globalThis.location = {{pathname: {json.dumps(path)}}};"
                  f"require('vm').runInThisContext({json.dumps(headless_oauth.REQUIREJS_NO_TIMEOUT)});"
                  f"{page_script};"
                  # node has a require function of its own: only a config object comes from the script
                  "console.log(JSON.stringify(typeof window.require === 'object' ? window.require : 'not set'))")
        result = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True, timeout=30)
        return json.loads(result.stdout)

    def test_config_of_the_page_gets_no_timeout(self):
        self.assertEqual({"baseUrl": "/am/x", "waitSeconds": 0},
                         self.require_after("/am/XUI/", "window.require = {baseUrl: '/am/x'}"))

    def test_a_timeout_the_page_sets_stays(self):
        self.assertEqual({"waitSeconds": 30}, self.require_after("/am/XUI/", "window.require = {waitSeconds: 30}"))

    def test_without_config_of_the_page(self):
        self.assertEqual({"waitSeconds": 0}, self.require_after("/am/XUI/", ""))

    def test_other_pages_are_left_alone(self):
        self.assertEqual("not set", self.require_after("/login/", ""))

    def test_registered_for_every_page(self):
        context = MagicMock()
        browser = MagicMock()
        browser.new_context.return_value = context
        context.new_page.side_effect = RuntimeError("stop here")
        playwright = MagicMock()
        playwright.sync_playwright.return_value.__enter__.return_value = MagicMock()
        with patch.object(headless_oauth, "playwright_sync", playwright), \
                patch.object(headless_oauth, "_launch_browser", return_value=(browser, True)):
            with self.assertRaises(Exception):
                headless_oauth._run_headless_oauth("https://example.com", "a@b.c", "pw", "mymop")
        context.add_init_script.assert_called_once_with(headless_oauth.REQUIREJS_NO_TIMEOUT)
