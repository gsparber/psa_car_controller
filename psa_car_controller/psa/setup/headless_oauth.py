import asyncio
import base64
import logging
import os
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlparse, parse_qs
try:
    from playwright import sync_api as playwright_sync
    from playwright.sync_api import Page
except ImportError:
    playwright_sync = None
    Page = None

logger = logging.getLogger(__name__)


def browser_installed() -> bool:
    """False without playwright, as in the -slim Docker images: the headless login can't even start then."""
    return playwright_sync is not None


# Selectors used by the Gigya login form
EMAIL_SELECTOR = '#gigya-login-form input[name="username"]'
PASSWORD_SELECTOR = '#gigya-login-form input[name="password"]'  # nosec dodgy: password
SUBMIT_SELECTOR = '#gigya-login-form input[type="submit"]'
REMEMBER_ME_SELECTOR = 'label[for="gigya-checkbox-remember"]'

# Consent page selectors: the id-dcr.<brand> page first, then ForgeRock AM
AUTHORIZE_SELECTORS = [
    '#consentbutton',
    'input[name="decision"][value="allow"]',
    'button[name="decision"][value="allow"]',
    '#allow',
    'input[name="allow"]',
    'button[name="allow"]',
    'input[type="submit"][value="Allow"]',
    'input[type="submit"][value="Erlauben"]',
    'input[type="submit"][value="Autoriser"]',
    '#cvs_from input[type="submit"]',
    # Stellantis's "Log in complete, ready to explore?" page (seen on Vauxhall, 2026-10)
    'input[type="submit"][value="CONTINUE"]',
    '#cvs_form input[type="submit"]',
]

# Generous: on a small Home Assistant VM or a Raspberry Pi the sign-in page alone can take a minute and a half
TIMEOUT_MS = 120_000
# Whole flow, page load included: some brands need about 2 minutes for login and consent
LOGIN_TIMEOUT_S = 180

# Page Stellantis redirects to when the flow fails, e.g. an expired consent context
OP_ERROR_PAGE = "OPErrorPage.php"
SESSION_EXPIRED_MESSAGE = "The login took too long and the session expired, please try again."

# The ForgeRock pages (/am/...) load their scripts with RequireJS, which gives up when no new script arrives within
# 7 s and leaves the page blank ("Loading..."). A busy Home Assistant VM can be that slow, so switch the limit off.
# The pages set their own config with `var require = {...}`, so add the setting to whatever they set.
REQUIREJS_NO_TIMEOUT = """(function () {
  if (location.pathname.indexOf('/am/') !== 0) { return; }
  var value = {waitSeconds: 0};
  Object.defineProperty(window, 'require', {
    configurable: true,
    get: function () { return value; },
    set: function (v) {
      if (v && typeof v === 'object' && !('waitSeconds' in v)) { v.waitSeconds = 0; }
      value = v;
    }
  });
})();"""


class HeadlessOAuthError(Exception):
    """Exception raised when headless OAuth fails, carrying debug info."""

    def __init__(self, message, url, html, logs, screenshot=None):  # pylint: disable=R0913,R0917
        super().__init__(message)
        self.url = url
        self.html = html
        self.logs = logs
        self.screenshot = screenshot


class PlaywrightNotInstalled(Exception):
    """Exception raised when Playwright is not installed."""


class FormException(Exception):
    """Exception raised when form submit fails."""


class OAuthTimeout(RuntimeError):
    """Raised when the authorization code never arrived, with the likely reason."""


class OAuthFlowError(RuntimeError):
    """Raised when Stellantis ended the flow on its error page."""


class LoginServerUnavailable(Exception):
    """The login server answered a page of the login with a server error (5xx): an outage on the side of PSA,
    waiting for the form or logging in by hand can't help. Nothing is kept, the next login starts afresh."""

    def __init__(self, status: int, url: str):
        self.status = status
        self.host = urlparse(url).hostname or "the login server"
        super().__init__(f"PSA can't be reached: its login server {self.host} answers with an error (HTTP {status}). "
                         "This is on the side of PSA, not of your settings. Please try again later.")


def server_error(response) -> bool:
    """A page of the login (not an image or a script of it) the server failed to answer."""
    try:
        return (response.status >= 500 and response.request.is_navigation_request()
                and response.frame.parent_frame is None)
    except Exception:  # pylint: disable=broad-except
        return False


def _fill_credentials(page: Page, email, password):
    """Fill the login form. Assumes the form is already visible."""
    logger.info("Filling credentials")
    # Use type instead of fill to be more human-like and avoid some bot detection
    page.click(EMAIL_SELECTOR)
    page.type(EMAIL_SELECTOR, email.strip().lower(), delay=50)
    page.click(PASSWORD_SELECTOR)
    page.type(PASSWORD_SELECTOR, password, delay=50)

    try:
        page.click(REMEMBER_ME_SELECTOR)
    except playwright_sync.TimeoutError:
        logger.warning("Remember me checkbox not found")
    submit_button = page.locator(SUBMIT_SELECTOR)
    submit_button.click()
    try:
        submit_button.wait_for(state="detached", timeout=10_000)
    except playwright_sync.TimeoutError:
        # Either a slow page or a form error: get_code keeps polling and reports the latter
        logger.info("Login form still present after submitting")


def check_for_error(page):
    if errors := page.locator('div.gigya-error-msg.gigya-form-error-msg.gigya-error-msg-active').all_inner_texts():
        raise FormException(f"Authentication failed: {errors}")


def _check_for_error_if_readable(page):
    """Raise the error the login form displays, if the page can be read at the moment."""
    try:
        check_for_error(page)
    except FormException:
        raise
    except Exception:  # pylint: disable=broad-except
        logger.debug("Could not read form errors", exc_info=True)


def parse_op_error(url: str):
    """Return the user-facing error if url is the Stellantis error page, else None."""
    parsed = urlparse(url)
    if not parsed.path.endswith("/" + OP_ERROR_PAGE):
        return None
    query = parse_qs(parsed.query)
    message = query.get("message", [""])[0]
    if "expired" in message.lower() or "took too long" in message.lower():
        return SESSION_EXPIRED_MESSAGE
    if message:
        return message
    if error_code := query.get("code", [""])[0]:
        return f"Stellantis reported error {error_code}"
    return "Stellantis reported an unknown error"


def get_code(page: Page, scheme: str, email: str, password: str,  # pylint: disable=R0913,R0917
             deadline: float, server_errors=()) -> str:
    """Wait until deadline for the OAuth code, handling login and consent pages as they appear.

    The Stellantis OAuth flow is driven by the Gigya JS SDK, which initializes
    asynchronously after the page loads. ``wait_until="networkidle"`` is
    unreliable here because the SDK has natural pauses that can be mistaken
    for network idle, causing ``goto`` to return before the login form is
    rendered. Instead, this loop polls for one of four outcomes:
    the login form (fill it and submit), a consent button (click it), the
    OAuth code in a redirected URL (return it), or an error shown by the login
    form or the Stellantis error page (raise it). A page of the login the server failed to answer
    (`server_errors`, (status, url) filled by the response listener) ends it at once.
    """
    code = [None]
    flow_error = [None]

    def inspect_url(url):
        if url.startswith(scheme + "://"):
            if code_found := parse_qs(urlparse(url).query).get("code", [None])[0]:
                code[0] = code_found
        elif op_error := parse_op_error(url):
            flow_error[0] = op_error
    page.on('request', lambda req: inspect_url(req.url))

    credentials_filled = False
    while time.time() < deadline:
        # The request listener misses a redirect that happened before it was registered
        inspect_url(page.url)
        if code[0]:
            return code[0]
        if flow_error[0]:
            raise OAuthFlowError(flow_error[0])
        if server_errors:
            raise LoginServerUnavailable(*server_errors[0])
        if credentials_filled:
            _check_for_error_if_readable(page)

        if not credentials_filled and page.is_visible(EMAIL_SELECTOR):
            _fill_credentials(page, email, password)
            credentials_filled = True
            continue

        for selector in AUTHORIZE_SELECTORS:
            if page.is_visible(selector):
                logger.info("Clicking authorization consent: %s", selector)
                page.click(selector)
                break

        time.sleep(1)

    # Prefer the error message the login form itself displays (wrong password, ...)
    _check_for_error_if_readable(page)
    raise OAuthTimeout(_timeout_reason(page, credentials_filled))


def _timeout_reason(page: Page, credentials_filled: bool) -> str:
    """Explain, in user terms, why no authorization code was received."""
    if not credentials_filled:
        return (f"the login form never appeared within {LOGIN_TIMEOUT_S}s (last page: {page.url}). "
                "The Stellantis site may be down, unreachable from this container, "
                "or it served a captcha / anti-bot page.")
    if page.is_visible(EMAIL_SELECTOR):
        return ("the login form was still displayed after submitting the credentials. "
                "The email or password is most likely wrong, or the site asked for an "
                "additional verification step.")
    return (f"login succeeded but the authorization page never redirected back to the app "
            f"(last page: {page.url}). The consent button may have changed and is no longer "
            "recognized.")


def _launch_browser(p):
    """Launch a Playwright chromium browser."""
    headless = len(os.environ.get("NO_HEADLESS", "")) == 0
    try:
        logger.info("Launching headless chromium")
        return p.chromium.launch(headless=headless), headless
    except Exception as exc:  # pylint: disable=broad-except
        logger.warning("Failed to launch chromium", exc_info=exc)
    raise PlaywrightNotInstalled("Could not launch chromium. "
                                 "Please run 'playwright install --with-deps chromium'")


def _run_headless_oauth(auth_url: str, email: str, password: str,  # pylint: disable=too-many-locals
                        scheme: str) -> str:
    """Run the Playwright sync flow. Must not be called inside a running event loop."""
    console_logs = []
    server_errors = []

    def on_console(msg):
        console_logs.append(f"[{msg.type}] {msg.text}")

    def on_page_error(error):
        # Uncaught errors (such as a script loader giving up) don't reach the console handler.
        console_logs.append(f"[pageerror] {str(error).splitlines()[0] if str(error) else error!r}")

    def on_response(response):
        logger.debug("Response: %s %s", response.status, response.url)
        console_logs.append(f"[response] {response.status} {response.url}")
        if server_error(response):
            server_errors.append((response.status, response.url))

    if not playwright_sync:
        raise PlaywrightNotInstalled("Playwright is not installed, run 'pip install playwright'")

    with playwright_sync.sync_playwright() as p:
        browser, headless = _launch_browser(p)
        context = browser.new_context()
        context.add_init_script(REQUIREJS_NO_TIMEOUT)
        pages = []

        def on_popup(popup):
            pages.append(popup)

        try:
            page = context.new_page()
            page.on("console", on_console)
            page.on("pageerror", on_page_error)
            page.on("response", on_response)
            page.on("popup", on_popup)
            deadline = time.time() + LOGIN_TIMEOUT_S
            # the first page already: in an outage the authorize page answers 503 and the form never comes
            response = page.goto(auth_url, wait_until="domcontentloaded", timeout=TIMEOUT_MS)
            if isinstance(getattr(response, "status", None), int) and response.status >= 500:
                raise LoginServerUnavailable(response.status, response.url)
            return get_code(page, scheme, email, password, deadline, server_errors=server_errors)
        except (playwright_sync.TimeoutError, RuntimeError, FormException) as e:
            logger.warning("Automatic login failed: %s", e)
            logger.debug("Headless OAuth traceback", exc_info=e)
            screenshot_b64 = None
            screenshot_page = pages[-1] if pages else page
            try:
                screenshot_bytes = screenshot_page.screenshot(timeout=0, animations="disabled")
                screenshot_b64 = base64.b64encode(screenshot_bytes).decode("ascii")
            except Exception as exc:  # pylint: disable=broad-except
                logger.debug("Could not capture screenshot: %s", exc)
            form_error = None
            try:
                check_for_error(page)
            except FormException as fe:
                # The real cause of the failure, e.g. Gigya error 403042
                # ("invalid login or password"): the login screen is
                # re-rendered in place, which is why the submit button
                # never detached.
                form_error = fe
            except Exception:  # pylint: disable=broad-except
                logger.debug("Could not check for form errors", exc_info=True)
            raise HeadlessOAuthError(
                f"Automatic login failed: {form_error or e}",
                url=page.url, html=page.content(), logs=console_logs,
                screenshot=screenshot_b64
            ) from e
        finally:
            if headless:
                browser.close()


def _event_loop_running() -> bool:
    """Whether an asyncio event loop is running in this thread.

    Checked in a helper so the control-flow ``RuntimeError`` raised by
    ``get_running_loop`` does not get chained onto later exceptions as a
    misleading "During handling of the above exception" traceback.
    """
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


def get_oauth_code_headless(auth_url: str, email: str, password: str,
                            scheme: str) -> str:
    """Automate PSA/Stellantis OAuth login using a headless Playwright chromium browser.

    Playwright's sync API cannot run inside a running asyncio event loop (e.g. a
    Dash callback). When that is the case, dispatch the work to a dedicated thread
    that has no event loop.
    """
    if not _event_loop_running():
        # No running loop: safe to call the sync API directly.
        return _run_headless_oauth(auth_url, email, password, scheme)

    # A loop is running (e.g. inside a Dash callback). Run the sync Playwright
    # flow in a separate thread with no event loop to avoid the
    # "Sync API inside the asyncio loop" error.
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(_run_headless_oauth, auth_url, email, password, scheme)
        return future.result()
