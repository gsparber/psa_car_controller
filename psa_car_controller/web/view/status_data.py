"""What the status page says: whether psacc works and whether PSA answers, from what psacc already knows.

Everything comes from what the normal requests of psacc recorded (/health, the login manager, the MQTT client, the
stored statuses): building it sends nothing to PSA and wakes no car. No VIN, position, mail address or token.
"""
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import List, Optional

from psa_car_controller.common.build_version import version_info
from psa_car_controller.psa.RemoteClient import MQTT_TOKEN_TTL
from psa_car_controller.psacc.application.health import controller_health
from psa_car_controller.psacc.model.car_status import status_updated_at
from psa_car_controller.web.view import settings, status_text

OK, WARN, ERROR, OFF, UNKNOWN = "ok", "warn", "error", "off", "unknown"
# the worst first: the sentence on top follows the worst row
RANK = {ERROR: 4, WARN: 3, UNKNOWN: 2, OFF: 1, OK: 0}

# what the home page notices and this page say about the login
LOGIN_NONE, LOGIN_REFUSED, LOGIN_SERVER_DOWN, LOGIN_TEMPORARY, LOGIN_UNKNOWN, LOGIN_VALID = \
    "none", "refused", "server_down", "temporary", "unknown", "valid"

# a parked car sends nothing new: an older report while the API answers means it is probably asleep
ASLEEP_AFTER = timedelta(minutes=30)

SETTINGS = "/config"
STATUS_PATH = settings.STATUS_PATH
LOG_IN = ("Log in again", SETTINGS)
ENODE_STATUS_URL = "https://status.enode.com/"


@dataclass
class Row:
    key: str
    title: str
    level: str
    state: str
    detail: str = ""
    # (text before the time, the time): "since" 09:12, "last answer" 09:12
    when: Optional[datetime] = None
    when_label: str = ""


@dataclass
class Overview:
    level: str
    sentence: str
    # (text, path) of what to do, None if there is nothing to do
    action: Optional[tuple] = None
    rows: List[Row] = field(default_factory=list)


def _wall(monotonic: Optional[float], now: datetime) -> Optional[datetime]:
    """A time.monotonic() of the login manager as a date."""
    if not isinstance(monotonic, (int, float)):
        return None
    return now - timedelta(seconds=max(0.0, time.monotonic() - monotonic))


def _date(value) -> Optional[datetime]:
    if isinstance(value, datetime):
        return value
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value)
        except ValueError:
            return None
    return None


def login_state(manager) -> str:
    """The login as the home page notices and the status page tell it; from what the last refresh recorded."""
    if manager is None:
        return LOGIN_NONE
    status = getattr(manager, "login_server_unavailable", lambda: None)()
    if isinstance(status, int) and status:
        return LOGIN_SERVER_DOWN
    if getattr(manager, "needs_login", False) is True:
        return LOGIN_REFUSED
    if not getattr(manager, "refresh_token", None) and not getattr(manager, "access_token", None):
        return LOGIN_NONE
    if getattr(manager, "last_refresh_error", None) is not None:
        return LOGIN_TEMPORARY
    if getattr(manager, "access_token", None) and getattr(manager, "login_server_answered_at", None) is not None:
        return LOGIN_VALID
    return LOGIN_UNKNOWN  # PSA didn't answer since the start


def _error_text(error: Optional[str]) -> Optional[str]:
    if not error:
        return None
    if error.startswith("http_"):
        return "HTTP " + error[5:]
    return {"network": "no answer (network)", "authentication": "not asked, no valid login"}.get(error, error)


def _outage_error(error: Optional[str]) -> bool:
    """An error that says PSA is down, not that something is wrong with this instance."""
    return error == "network" or (bool(error) and error.startswith("http_5"))


def _psacc_row(myp, health: dict) -> Row:
    version, _ = version_info()
    if myp is None:
        return Row("psacc", "psacc", WARN, "Waiting for setup", f"{version}. No PSA account set up yet.")
    attempts = [_date(vehicle.get("last_status_attempt")) for vehicle in health.get("vehicles", [])]
    attempts = [date for date in attempts if date]
    next_in = (health.get("rate_limit") or {}).get("next_refresh_in_seconds")
    if next_in is None:
        plan = "Asks PSA only when a client asks, no refresh loop."
    elif next_in < 60:
        plan = "Next poll in less than a minute."
    else:
        plan = f"Next poll in {round(next_in / 60)} min."
    return Row("psacc", "psacc", OK, "Running", f"{version}. {plan}",
               max(attempts) if attempts else None, "last poll")


def _login_row(myp, state: str, now: datetime) -> Row:
    manager = getattr(myp, "manager", None)
    if state == LOGIN_NONE:
        return Row("login", "Login", OFF, "Not set up", "Log in from the settings page.")
    if state == LOGIN_REFUSED or (state == LOGIN_SERVER_DOWN and manager.needs_login):
        since = _wall(getattr(manager, "grant_first_rejected_at", None) or getattr(manager, "grant_rejected_at", None),
                      now)
        detail = "PSA refused the login. Nothing new comes from the car and no command can be sent before a new login."
        if state == LOGIN_SERVER_DOWN:
            detail += " Log in again once PSA can be reached."
        return Row("login", "Login", ERROR, "Refused", detail, since, "since")
    if state == LOGIN_VALID:
        return Row("login", "Login", OK, "Valid", "Renewed on its own.",
                   getattr(manager, "login_server_answered_at", None), "last renewed")
    if state == LOGIN_UNKNOWN:
        return Row("login", "Login", UNKNOWN, "Not checked yet", "Waiting for the first answer of PSA since the start.")
    return Row("login", "Login", WARN, "Can't be checked",
               "Kept: PSA can't be reached to renew it. No new login is needed.",
               getattr(manager, "login_server_error_at", None), "last try")


def _login_server_row(myp) -> Row:
    manager = getattr(myp, "manager", None)
    title = "PSA login server"
    if manager is None:
        return Row("login_server", title, UNKNOWN, "Unknown", "No PSA account set up yet.")
    error = getattr(manager, "login_server_error", None)
    error_at = getattr(manager, "login_server_error_at", None)
    last = f"Last error: {error}." if error and isinstance(error_at, datetime) else "No error since the start."
    down_since = getattr(manager, "login_server_down_since", None)
    if isinstance(down_since, datetime):
        return Row("login_server", title, ERROR, "Not reachable",
                   f"{last} On the side of PSA, psacc tries again on its own.", down_since, "since")
    answered = getattr(manager, "login_server_answered_at", None)
    if isinstance(answered, datetime):
        return Row("login_server", title, OK, "Reachable", last, answered, "last answer")
    return Row("login_server", title, UNKNOWN, "Not asked yet", "No answer since the start.")


@dataclass
class Causes:
    """Why commands or new data can't come, the same for every row and the sentence on top."""
    refused: bool = False  # PSA refused the login: it answers, but nothing is asked for before a new login
    login_down: bool = False  # the login server can't be reached: no token can be renewed
    api_outage: Optional[str] = None  # the vehicle data API doesn't answer: "HTTP 503", "no answer (network)"
    api_error: Optional[str] = None  # it answers with an error, e.g. "HTTP 400"
    rate_limited: bool = False
    auto_stop: bool = False  # the automatic charge stop is set for a car
    login_unknown: bool = False  # PSA didn't answer a login since the start

    @property
    def psa_down(self) -> bool:
        return self.login_down or self.api_outage is not None

    def no_data_text(self) -> Optional[str]:
        """Why nothing new comes from the car, None if nothing stops it."""
        if self.refused:
            return "PSA refused the login: nothing new is asked for before a new login."
        if self.login_down:
            return "The login server of PSA can't be reached, so no new data can be asked for."
        if self.api_outage:
            return f"The vehicle data API of PSA doesn't answer ({self.api_outage})."
        if self.api_error:
            return f"PSA answers the data requests with an error ({self.api_error})."
        if self.rate_limited:
            return "PSA asked psacc to slow down, it waits on its own."
        return None


def _causes(controller, myp, health: dict, login: str) -> Causes:
    manager = getattr(myp, "manager", None)
    vehicles = health.get("vehicles") or []
    causes = Causes(refused=getattr(manager, "needs_login", False) is True,
                    login_down=isinstance(getattr(manager, "login_server_down_since", None), datetime)
                    or login in (LOGIN_SERVER_DOWN, LOGIN_TEMPORARY),
                    rate_limited=bool((health.get("rate_limit") or {}).get("active")),
                    login_unknown=login == LOGIN_UNKNOWN)
    for vehicle in vehicles:
        error = vehicle.get("last_error")
        if not error or error == "authentication" or error == "http_429":
            continue
        if _outage_error(error) and vehicle.get("status_outdated"):
            causes.api_outage = causes.api_outage or _error_text(error)
        elif not _outage_error(error) and vehicle.get("status_outdated"):
            causes.api_error = causes.api_error or _error_text(error)
    for car in getattr(myp, "vehicles_list", None) or []:
        try:
            if controller.chc.get(car.vin).auto_stop_on() is True:
                causes.auto_stop = True
        except Exception:  # pylint: disable=broad-except
            pass
    return causes


def _api_row(health: dict, causes: Causes) -> Row:
    # pylint: disable=too-many-return-statements
    title = "Vehicle data API"
    vehicles = health.get("vehicles")
    if vehicles is None:
        return Row("api", title, UNKNOWN, "Unknown", "No PSA account set up yet.")
    if not vehicles:
        return Row("api", title, UNKNOWN, "No car", "The account has no car.")
    successes = [_date(vehicle.get("last_status_success")) for vehicle in vehicles]
    last_success = max((date for date in successes if date), default=None)
    failing = [vehicle for vehicle in vehicles if vehicle.get("last_error")]
    since = _date(failing[0].get("status_failing_since")) if failing else None
    if causes.refused:
        # whatever it answered before: nothing is asked for now
        detail = "PSA refused the login, so the data isn't asked for."
        if last_success:
            detail += f" Last good answer {status_text.format_updated(last_success)}."
        return Row("api", title, ERROR, "Not asked", detail, since, "since")
    if all(vehicle.get("last_status_attempt") is None for vehicle in vehicles):
        return Row("api", title, UNKNOWN, "Not asked yet", "No request since the start.")
    if causes.rate_limited:
        wait = (health.get("rate_limit") or {}).get("retry_in_seconds") or 0
        wait_text = f", {round(wait / 60)} min" if wait >= 60 else ""
        return Row("api", title, WARN, "Slowed down",
                   f"PSA answered: too many requests. psacc waits on its own{wait_text}.", last_success,
                   "last good answer")
    if not failing:
        problems = health.get("data_supply_problems") or []
        if "no_recent_status" in problems:
            return Row("api", title, WARN, "No recent answer", "The last good answer is old.", last_success,
                       "last good answer")
        return Row("api", title, OK, "Answers", "No error.", last_success, "last good answer")
    error = failing[0].get("last_error")
    if error == "authentication":
        return Row("api", title, WARN, "Not asked",
                   "No valid access token: the login server of PSA can't be reached to renew it. psacc tries again "
                   "on its own.", since, "since")
    detail = f"Last error: {_error_text(error)}."
    if last_success:
        detail += f" Last good answer {status_text.format_updated(last_success)}."
    if failing[0].get("status_outdated"):
        return Row("api", title, ERROR, "Not answering",
                   detail + (" On the side of PSA, psacc tries again on its own." if _outage_error(error) else ""),
                   since, "since")
    return Row("api", title, WARN, "Errors", detail + " psacc tries again on its own.", since, "since")


def _remote_token_valid_until(remote) -> Optional[datetime]:
    """Until when the remote token renewed last is probably valid, None if it was never renewed since the start."""
    renewed = [date for date in (getattr(getattr(remote, "remoteCredentials", None), "last_update", None),
                                 getattr(remote, "remote_token_last_update", None)) if isinstance(date, datetime)]
    if not renewed:
        return None
    last = max(date if date.tzinfo else date.astimezone() for date in renewed)
    return last + timedelta(seconds=MQTT_TOKEN_TTL)


def _mqtt_row(controller, health: dict, causes: Causes, now: datetime) -> Row:
    """Whether commands can be sent: the connection to the broker alone doesn't say it, the remote token has to be
    renewed too, which needs the login and the login server of PSA."""
    # pylint: disable=too-many-return-statements
    title = "Commands over MQTT"
    state = settings.remote_state()  # the same states as the settings page
    if state == settings.REMOTE_OFF:
        return Row("mqtt", title, OFF, "Off", "Remote control is turned off: psacc only reads the car. No error.")
    if state == settings.REMOTE_SETUP:
        return Row("mqtt", title, OFF, "Not set up", "Commands need the SMS code setup on the settings page.")
    last_connect = _date(health.get("last_connect"))
    connected = health.get("mqtt_connected") is True
    link = "Connected to the broker, but" if connected else "Not connected to the broker, and"
    when = (last_connect, "connected" if connected else "last connected")
    auto_stop = " The automatic charge stop can't work either." if causes.auto_stop else ""
    if causes.refused:
        return Row("mqtt", title, ERROR, "Can't send",
                   f"{link} PSA refused the login: commands can't be sent until you log in again.{auto_stop}", *when)
    remote = getattr(getattr(controller, "myp", None), "remote_client", None)
    if causes.login_down:
        valid_until = _remote_token_valid_until(remote)
        if valid_until is not None and valid_until > now:
            return Row("mqtt", title, WARN, "Uncertain",
                       f"{link} the login server of PSA can't be reached, so the remote token can't be renewed. "
                       f"Commands work only if the last one is really still valid (it lasts about "
                       f"{MQTT_TOKEN_TTL // 60} min, so until {status_text.format_updated(valid_until)} at most); "
                       f"otherwise they can't be sent right now."
                       + (" The automatic charge stop depends on it too." if causes.auto_stop else ""), *when)
        return Row("mqtt", title, WARN, "Can't send now",
                   f"{link} the login server of PSA can't be reached, so the remote token can't be renewed: commands "
                   f"can't be sent right now. psacc tries again on its own.{auto_stop}", *when)
    if state == settings.REMOTE_PAUSED:
        return Row("mqtt", title, WARN, "Paused",
                   f"PSA slowed down the remote token, psacc tries again on its own.{auto_stop}", *when)
    failures = health.get("consecutive_auth_failures") or 0
    if failures:
        return Row("mqtt", title, ERROR, "Refused",
                   f"The broker refused the remote login {failures} times in a row. See the settings page.{auto_stop}",
                   last_connect, "last connected")
    token_error = getattr(remote, "token_error", None)
    if token_error:
        return Row("mqtt", title, WARN, "Can't send now",
                   settings.TOKEN_ERROR_TEXT.get(token_error, "The remote token can't be renewed.") + auto_stop, *when)
    if state == settings.REMOTE_OK and causes.login_unknown:
        return Row("mqtt", title, UNKNOWN, "Not checked yet",
                   "Connected to the broker. Whether the remote token can be renewed is known after the first answer "
                   "of PSA since the start.", last_connect, "connected")
    if state == settings.REMOTE_OK:
        return Row("mqtt", title, OK, "Ready", "Connected to the broker, the remote token is renewed: commands "
                   "reach the car.", last_connect, "connected")
    if last_connect is None:
        return Row("mqtt", title, UNKNOWN, "Connecting", "Not connected yet since the start.")
    return Row("mqtt", title, WARN, "Disconnected", f"Reconnects on its own.{auto_stop}", last_connect,
               "last connected")


def _car_title(car, index: int, count: int) -> str:
    return car.label if getattr(car, "label", None) else ("Car" if count == 1 else f"Car {index + 1}")


def _updated(car) -> Optional[datetime]:
    try:
        updated = status_updated_at(car.status) if car.status is not None else None
    except AttributeError:
        return None
    if isinstance(updated, datetime) and updated.tzinfo is None:
        updated = updated.replace(tzinfo=timezone.utc)
    return updated if isinstance(updated, datetime) else None


def _car_rows(myp, health: dict, causes: Causes, now: datetime) -> List[Row]:
    rows = []
    cars = list(getattr(myp, "vehicles_list", None) or [])
    supply = health.get("vehicles") or []
    for index, car in enumerate(cars):
        key, title = f"car{index}", _car_title(car, index, len(cars))
        vehicle = supply[index] if index < len(supply) else {}
        updated = _updated(car)
        if updated is None:
            rows.append(Row(key, title, UNKNOWN, "No report yet",
                            causes.no_data_text() or "Nothing received from the car yet."))
            continue
        if vehicle.get("last_status_attempt") is None and not causes.refused:
            rows.append(Row(key, title, UNKNOWN, "Not asked yet", "The report kept from before the start.", updated,
                            "last report"))
            continue
        cause = causes.no_data_text()
        if causes.refused or vehicle.get("last_error") or (cause and not causes.rate_limited):
            rows.append(Row(key, title, WARN, "No new report", cause or "Its last status request failed.", updated,
                            "last report"))
        elif now - updated > ASLEEP_AFTER:
            rows.append(Row(key, title, OK, "Probably asleep",
                            "The API answers, the car just has nothing new: parked and asleep. No error.",
                            updated, "last report"))
        else:
            rows.append(Row(key, title, OK, "Reporting", "", updated, "last report"))
    return rows


def _sentence(rows: dict, login: str, causes: Causes):
    """The sentence on top: the overall state and what to do, from the causes and the worst row."""
    if login == LOGIN_NONE:
        return ERROR, "psacc isn't set up yet. Log in.", ("Log in", SETTINGS)
    if causes.refused:
        # the link says what to do, the sentence why
        if causes.psa_down:
            return ERROR, "PSA refused the login, and PSA can't be reached right now.", \
                ("Log in again once it's back", SETTINGS)
        return ERROR, "PSA refused the login.", LOG_IN
    if causes.psa_down:
        return WARN, "psacc is running, but PSA can't be reached right now. Nothing to do here.", None
    if rows["api"].level == ERROR:
        return ERROR, "psacc is running, but PSA doesn't send the car's data. Nothing to do here, it tries again.", \
            None
    if rows["mqtt"].level == ERROR:
        return ERROR, "Reading the car works, but commands don't reach it. Check remote control.", \
            ("Settings", SETTINGS)
    worst = max((row.level for row in rows.values()), key=RANK.get)
    if worst in (WARN, ERROR):
        return WARN, "psacc is running, with a passing problem below. Nothing to do here.", None
    if worst == UNKNOWN:
        return UNKNOWN, "psacc just started and waits for the first answers of PSA.", None
    return OK, "Everything works.", None


def build(controller, now: Optional[datetime] = None) -> Overview:
    """The status page: the sentence on top and the rows, from what psacc already knows."""
    now = now or datetime.now(timezone.utc)
    myp = getattr(controller, "myp", None)
    health, _ = controller_health(controller)
    login = login_state(getattr(myp, "manager", None))
    causes = _causes(controller, myp, health if myp is not None else {}, login)
    rows = {
        "psacc": _psacc_row(myp, health),
        "login": _login_row(myp, login, now),
        "login_server": _login_server_row(myp),
        "api": _api_row(health if myp is not None else {}, causes),
        "mqtt": _mqtt_row(controller, health, causes, now),
    }
    cars = _car_rows(myp, health, causes, now)
    level, sentence, action = _sentence({**rows, **{row.key: row for row in cars}}, login, causes)
    return Overview(level, sentence, action, list(rows.values()) + cars)
