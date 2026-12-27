import json
import logging
import threading
from copy import copy
from datetime import UTC, datetime, timedelta
from hashlib import md5
from time import sleep


from psa_car_controller.common import events
from psa_car_controller.psa.constants import DISCONNECTED, INPROGRESS, FINISHED, STOPPED
from psa_car_controller.psa.mqtt_event import mqtt_charging_status
from psa_car_controller.common.utils import RateLimitException, atomic_write, parse_hour
from psa_car_controller.psacc.repository.db import Database
from psa_car_controller.psacc.repository.trips import as_utc
from .psa_client import PSAClient

logger = logging.getLogger(__name__)

# phases of the automatic stop, shown on the charge page and in /charge_control
WATCHING = "watching"  # charging below the limit
WAITING = "waiting"  # the stop was sent, the status is checked MQTT_TIMEOUT s later
CONFIRMED = "confirmed"  # the status after the stop says the car doesn't charge anymore
UNCONFIRMED = "unconfirmed"  # the status after the stop says nothing, the next refreshes decide
RETRYING = "retrying"  # still charging after the stop, it was sent again
GAVE_UP = "gave_up"  # still charging after MAX_STOP_ATTEMPTS stops
NOT_SENT = "not_sent"  # the stop couldn't be published (no MQTT connection, no remote token)
REASON_LIMIT = "limit"
REASON_STOP_HOUR = "stop_hour"


def describe_settings(threshold, stop_hour, estimate=False, stop_margin=0) -> str:
    """The automatic stop as set, for the event log."""
    stop_hour = stop_hour if stop_hour and any(stop_hour) else None
    if threshold >= 100 and not stop_hour:
        return "off"
    parts = []
    if threshold < 100:
        if estimate:
            parts.append(f"at {threshold} % (estimated level)")
        elif stop_margin:
            parts.append(f"at {threshold - stop_margin} % ({stop_margin} % before {threshold} %)")
        else:
            parts.append(f"at {threshold} %")
    if stop_hour:
        parts.append(f"at {stop_hour[0]:02d}:{stop_hour[1]:02d}")
    return " or ".join(parts)


class ChargeControl:
    MQTT_TIMEOUT = 60
    # most minutes between two wakeups of a charging car (wakeup_timeout is the fewest): far from
    # the threshold they get rarer (#1130: a slow charge doesn't update the api for a long time,
    # and waking the car up every refresh only drains its 12V battery)
    MAX_WAKEUP_TIMEOUT = 60
    # fewest minutes between two wakeups while the API doesn't answer: the car can't fix most of
    # these failures, and its battery level stays unknown until the API answers again anyway
    OUTDATED_WAKEUP_TIMEOUT = 30
    # minutes without news from a charging car after which the API answers, but its level says nothing:
    # more than one wakeup went unanswered by then, however rare they are. Only during a charge: a parked
    # car has nothing new to send, so its old date is normal and its level is the real one.
    STALE_CHARGE_TIMEOUT = 2 * MAX_WAKEUP_TIMEOUT
    # a stop that didn't take is sent twice in a row, then once every LATE_RETRY_INTERVAL minutes while the car
    # still charges over the limit, MAX_STOP_ATTEMPTS times in all: a car can miss a stop (seen on a Mokka-e)
    LATE_RETRY_INTERVAL = 15
    MAX_STOP_ATTEMPTS = 4
    # The car sends its level only every 10-15 minutes while charging (a Mokka-e: about 4 % each time), so waiting
    # for it to report the limit ends the charge a few % above. The level is estimated from how fast it rises:
    # not further than this from the last report, the car is woken up instead,
    MAX_ESTIMATE_MINUTES = 30
    # and a little ahead: the car stopped about 20 s after the stop was sent (e-208, 10 Nov 2026),
    STOP_DELAY_MINUTES = 0.5
    # plus half the time to the next refresh, so the charge ends as often a little below the limit as above it
    # (with the whole of it, always below). Not more than this, a refresh can be put off a long time.
    MAX_REFRESH_LEAD_MINUTES = 10
    # How fast the charge goes comes from the charging rate the car sends (km of range per hour): it changes as soon
    # as the power does (an e-208 on 10 Nov 2026: 64 km/h up to 47 %, 50 up to 56 %, then 42, so 11 kW then about
    # 7.5 kW). How much of it ends up in the battery is learned from the levels of the last charges recorded:
    LEARN_CHARGES = 10
    # with at least this many % over them, else all of it. Steps between two levels further apart than this say
    # nothing about the rate, the car didn't report in between.
    MIN_LEARN_LEVELS = 10
    MAX_LEARN_GAP_MINUTES = 60
    SPEED_FACTOR_RANGE = (0.5, 1.5)
    # Without a rate, the speed comes from the levels of the last minutes of this charge: the first report of
    # each one, the car reports the same level twice after a wakeup. 4 reports were about 15 minutes, too short
    # for levels in whole %: 3 % or 4 % in 15 minutes changed the speed by a quarter.
    LEVEL_WINDOW_MINUTES = 45
    # largest stop_margin, in %
    MAX_STOP_MARGIN = 20

    # pylint: disable-next=too-many-arguments,too-many-positional-arguments
    def __init__(self, psacc: PSAClient, vin, percentage_threshold, stop_hour, estimate=False, stop_margin=0):
        self.vin = vin
        self.percentage_threshold = percentage_threshold
        self.set_stop_hour(stop_hour)
        self.set_estimate(estimate, stop_margin)
        self.psacc = psacc
        self.retry_count = 0
        self.wakeup_timeout = 10
        self._last_wakeup = None
        self._last_stop_at = None
        # (date the level was first reported, level) during the current charge
        self._level_points = []
        # share of the charging rate that ends up in the battery, learned from the last charges
        self._speed_factor = 1.0
        self._speed_factor_source = "not learned yet"
        self._state = None
        # remote control off: the charge is followed and estimated, nothing is sent to the car
        self.watch_only = False
        self._would_stop_noted = False
        # the warning that the level of the charge is too old to decide from was given, once per time it is
        self._too_old_warned = False
        # the warning that the stop can't work without a login was given, once per time there is none
        self._no_login_warned = False

    def set_estimate(self, estimate, stop_margin=0):
        """estimate: stop when the level estimated between two reports reaches the limit. Without it, stop_margin %
        below the limit: the car reports its level only every few % while charging. Invalid values are the defaults:
        they are optional, the limit itself must not be lost because of them."""
        self.estimate = estimate is True
        valid = isinstance(stop_margin, int) and not isinstance(stop_margin, bool) and \
            0 <= stop_margin <= self.MAX_STOP_MARGIN
        if not valid:
            logger.warning("Invalid stop margin %r for %s, using 0", stop_margin, self.vin)
        self.stop_margin = stop_margin if valid else 0

    def stop_level(self):
        """The battery level at which the charge is stopped."""
        if self.estimate or self.percentage_threshold >= 100:
            return self.percentage_threshold
        return max(self.percentage_threshold - self.stop_margin, 0)

    def set_stop_hour(self, stop_hour):
        if stop_hour is None or stop_hour == [0, 0]:
            self._stop_hour = None
            self._next_stop_hour = None
        else:
            self._stop_hour = stop_hour
            self._next_stop_hour = datetime.now().replace(hour=stop_hour[0], minute=stop_hour[1], second=0)
            if self._next_stop_hour < datetime.now():
                self._next_stop_hour += timedelta(days=1)

    def get_stop_hour(self):
        return self._stop_hour

    def _set_state(self, phase, reason=None, message="", level=logging.INFO):
        """What the automatic stop does, for the charge page; recorded as an event when it changes."""
        previous = self._state
        self._state = {"phase": phase, "reason": reason if reason is not None else (previous or {}).get("reason"),
                       "message": message, "attempts": self.retry_count,
                       "since": datetime.now(UTC) if previous is None or previous["phase"] != phase
                       else previous["since"]}
        if previous is None or (previous["phase"], previous["message"]) != (phase, message):
            if phase != WATCHING or previous is None or previous["phase"] != WATCHING:
                events.record(events.CHARGE_CONTROL, message, vin=self.vin, level=level)

    def get_state(self) -> dict:
        """The automatic stop now, with the answer of the car to the last charge command: None while it has nothing
        to do."""
        state = dict(self._state) if self._state else None
        if state is not None:
            state["since"] = state["since"].isoformat()
            state["command"] = self._last_charge_command()
        return state

    def _last_charge_command(self):
        try:
            commands = [command for command in self.psacc.remote_client.commands.to_list(self.vin)
                        if command["name"] == "/VehCharge"]
        except (AttributeError, TypeError, KeyError):
            return None
        if not commands:
            return None
        last = commands[-1]
        return {"correlation_id": last["correlation_id"], "status": last["status"], "pending": last["pending"],
                "error": last["error"], "sent_at": datetime.fromtimestamp(last["sent_at"], UTC).isoformat()}

    def _send_charge_now(self, charge: bool, reason=None) -> bool:
        """charge_now, counted as an attempt. False when it couldn't be sent: no MQTT connection or remote token,
        the late retry sends it again."""
        sent = self.psacc.remote_client.charge_now(self.vin, charge)
        self.retry_count += 1
        self._last_stop_at = datetime.now(UTC)
        if sent is False:
            action = "start" if charge else "stop"
            logger.error("Can't send the %s of the charge of %s (attempt %d)", action, self.vin, self.retry_count)
            if not charge:
                self._set_state(NOT_SENT, reason, f"The stop ({self._reason_text(reason)}) couldn't be sent, attempt "
                                f"{self.retry_count}: no connection to the car, it is tried again",
                                level=logging.ERROR)
            return False
        return True

    def control_charge_with_ack(self, charge: bool, reason=None):
        if not self._send_charge_now(charge, reason):
            return False
        if not charge:
            self._set_state(WAITING, reason, f"Stop sent ({self._reason_text(reason)}), attempt {self.retry_count}: "
                            f"checking in {ChargeControl.MQTT_TIMEOUT} s if the car stopped")
        sleep(ChargeControl.MQTT_TIMEOUT)
        # part of the refresh loop: it asks PSA as the loop does, the stored status would hide the result
        vehicle_status = self.psacc.get_vehicle_info(self.vin, scheduled=True)
        status = self._charging_status(vehicle_status)
        if status is None or self.psacc.vehicles_list.get_car_by_vin(self.vin).status_outdated \
                or self._charge_status_stale(vehicle_status, status):
            # sending the command again wouldn't tell more, the next refreshes decide
            logger.warning("Can't check if the charge of %s changed, its status is unknown or outdated", self.vin)
            if not charge:
                self._set_state(UNCONFIRMED, message="Can't tell yet if the car stopped: its status is unknown or "
                                                     "outdated, the next refreshes decide", level=logging.WARNING)
            return False
        if status in (FINISHED, DISCONNECTED):
            logger.warning("Car state isn't compatible with charging %s", status)
        if (status == INPROGRESS) != charge:
            logger.warning("retry to control the charge of %s", self.vin)
            if not self._send_charge_now(charge):
                return False
            if not charge:
                self._set_state(RETRYING, message=f"Still charging after the stop, sent again (attempt "
                                f"{self.retry_count})", level=logging.WARNING)
            return False
        self.retry_count = 0
        if not charge:
            level = vehicle_status.get_energy('Electric').level
            self._set_state(CONFIRMED, message=f"Charge stopped, battery {level} % (status {status})")
        return True

    @staticmethod
    def _reason_text(reason):
        return {REASON_LIMIT: "battery limit", REASON_STOP_HOUR: "stop time"}.get(reason, "charge control")

    def _record_level(self, electric) -> bool:
        """Keep the levels of this charge, they tell how fast it goes: the first report of each one, over the last
        LEVEL_WINDOW_MINUTES and the one before. True for a new level."""
        updated_at = getattr(electric, "updated_at", None)
        level = getattr(electric, "level", None)
        if not isinstance(updated_at, datetime) or not isinstance(level, (int, float)):
            return False
        if self._level_points and (self._level_points[-1][0] >= updated_at or self._level_points[-1][1] == level):
            return False
        points = self._level_points + [(updated_at, level)]
        window_start = updated_at - timedelta(minutes=self.LEVEL_WINDOW_MINUTES)
        while len(points) > 2 and points[1][0] <= window_start:
            points.pop(0)
        self._level_points = points
        return True

    @staticmethod
    def _rate_speed(level, rate, autonomy):
        """% per minute from the charging rate in km of range per hour: 1 % is autonomy / level km. None when a
        value is missing or zero."""
        values = (level, rate, autonomy)
        if not all(isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0 for v in values):
            return None
        return rate * level / autonomy / 60

    def learn_speed_factor(self):
        """How much of the charging rate ended up in the battery over the last charges recorded: the % they gained
        between two levels against the % their rate promised."""
        try:
            curves = Database.get_last_battery_curves(self.vin, self.LEARN_CHARGES)
        except Exception as e:  # pylint: disable=broad-except
            # no database, or none yet: the estimate works without it
            logger.debug("speed of the charge of %s not learned: %s", self.vin, e)
            return
        gained = expected = 0
        for curve in curves:
            for start, end in zip(curve, curve[1:]):
                speed = self._rate_speed(start.level, start.rate, start.autonomy)
                try:
                    minutes = (as_utc(end.date) - as_utc(start.date)).total_seconds() / 60
                    gain = end.level - start.level
                except (AttributeError, TypeError):
                    continue
                if speed is None or not 0 < minutes <= self.MAX_LEARN_GAP_MINUTES or gain <= 0:
                    continue
                gained += gain
                expected += speed * minutes
        if gained < self.MIN_LEARN_LEVELS:
            self._speed_factor, self._speed_factor_source = 1.0, f"not learned, {gained} % recorded"
            return
        low, high = self.SPEED_FACTOR_RANGE
        self._speed_factor = min(max(gained / expected, low), high)
        self._speed_factor_source = f"learned from {gained} % in {len(curves)} charges"

    def _percent_per_minute(self, electric):
        """(speed of the charge in % per minute, where it comes from): from the charging rate, else from the levels
        reported during it, else from the time left to 100 %; (None, why not) if none tells."""
        rate = getattr(getattr(electric, "charging", None), "charging_rate", None)
        autonomy = getattr(electric, "autonomy", None)
        speed = self._rate_speed(getattr(electric, "level", None), rate, autonomy)
        if speed is not None:
            return speed * self._speed_factor, \
                f"rate {rate} km/h, {autonomy} km at {electric.level} %, x {self._speed_factor:.2f} " \
                f"({self._speed_factor_source})"
        if len(self._level_points) >= 2:
            (first_at, first_level), (last_at, last_level) = self._level_points[0], self._level_points[-1]
            minutes = (last_at - first_at).total_seconds() / 60
            if minutes >= 10 and last_level > first_level:
                return (last_level - first_level) / minutes, \
                    f"{len(self._level_points)} levels, {first_level} → {last_level} % in {minutes:.0f} min"
        try:
            level = float(electric.level)
            remaining = parse_hour(electric.charging.remaining_time)
            remaining_minutes = remaining[0] * 60 + remaining[1] + remaining[2] / 60
        except (AttributeError, TypeError, ValueError, IndexError):
            return None, "too few reports and no remaining time"
        if remaining_minutes <= 0 or level >= 100:
            return None, "too few reports and no remaining time"
        return (100 - level) / remaining_minutes, f"remaining time {electric.charging.remaining_time} to 100 %"

    def lead_minutes(self):
        """How far ahead the level is estimated: until the car stops, and half the time to the next refresh."""
        refresh = getattr(self.psacc, "refresh_delay", 0)
        refresh_minutes = refresh / 60 if isinstance(refresh, (int, float)) and refresh > 0 else 0
        return self.STOP_DELAY_MINUTES + min(refresh_minutes, self.MAX_REFRESH_LEAD_MINUTES) / 2

    def estimated_level(self, vehicle_status):
        """Battery level lead_minutes() from now, from the last one reported and the speed of the charge; None when
        it can't be estimated. How it was estimated goes to the debug log."""
        electric = vehicle_status.get_energy('Electric')
        minutes = self._minutes_since_update(vehicle_status)
        speed, source = self._percent_per_minute(electric)
        if speed is None or not 0 <= minutes <= self.MAX_ESTIMATE_MINUTES:
            logger.debug("estimate of %s: none, %s", self.vin,
                         source if speed is None else f"last report {minutes:.0f} min ago, over "
                         f"{self.MAX_ESTIMATE_MINUTES} min")
            return None
        # the level is whole %: it rose from the first report of it, the later ones of it only say it's not higher
        if self._level_points and self._level_points[-1][1] == electric.level:
            minutes = max(minutes, (datetime.now(UTC) - self._level_points[-1][0]).total_seconds() / 60)
        lead = self.lead_minutes()
        try:
            estimated = min(float(electric.level) + speed * (minutes + lead), 100)
        except (TypeError, ValueError):
            return None
        logger.debug("estimate of %s: %.1f %% = %s %% first reported %.1f min ago + %.3f %%/min (%s) * (%.1f + "
                     "%.1f min ahead), limit %s %%", self.vin, estimated, electric.level, minutes, speed, source,
                     minutes, lead, self.percentage_threshold)
        return estimated

    def forecast(self, vehicle_status):
        """The estimate of the charge going on, for the charge page: the level, since when the car reports it, the
        speed in % per minute and where it comes from, the limit and when it is reached; None without a limit or
        a speed. With the estimate off too: it shows how close the stop at the report of the limit will be."""
        if self.percentage_threshold >= 100 or self._charging_status(vehicle_status) != INPROGRESS:
            return None
        electric = vehicle_status.get_energy('Electric')
        level, since = electric.level, electric.updated_at
        if not isinstance(level, (int, float)) or not isinstance(since, datetime):
            return None
        if self._speed_factor_source == "not learned yet":
            self.learn_speed_factor()
        speed, source = self._percent_per_minute(electric)
        if speed is None or speed <= 0:
            return None
        if self._level_points and self._level_points[-1][1] == level:
            since = min(since, self._level_points[-1][0])
        limit = self.stop_level()
        return {"level": level, "since": since, "speed": speed, "source": source, "limit": limit,
                "at": since + timedelta(minutes=max(limit - level, 0) / speed)}

    def _late_retry_due(self, now_utc: datetime):
        if self.retry_count >= self.MAX_STOP_ATTEMPTS:
            return False
        return self._last_stop_at is None or \
            (now_utc - self._last_stop_at).total_seconds() >= 60 * self.LATE_RETRY_INTERVAL

    @staticmethod
    def _charging_status(vehicle_status):
        """The charging status of the car, None if the API didn't send it."""
        if vehicle_status is None:
            return None
        charging = vehicle_status.get_energy('Electric').charging
        return None if charging is None else charging.status

    @staticmethod
    def _minutes_since_update(vehicle_status):
        """Age of the battery level: the date of the status also moves with the position."""
        last_update = vehicle_status.get_energy('Electric').updated_at
        if last_update is None:
            return float('inf')
        return (datetime.now(UTC) - last_update).total_seconds() / 60

    def _charge_status_stale(self, vehicle_status, status):
        """The API answers but the charging car doesn't: as outdated as when the API fails."""
        if status != INPROGRESS:
            return False
        minutes_since_update = self._minutes_since_update(vehicle_status)
        return self.STALE_CHARGE_TIMEOUT < minutes_since_update < float('inf')

    def force_update(self, vehicle_status, outdated=False, stale=False):
        # force update if the car doesn't send info during wakeup_interval() minutes. The time of
        # the last wakeup counts too: a car which doesn't answer keeps the old updated_at, so it was
        # woken up again on every refresh until the wakeup rate limit stopped it (#1130).
        now = datetime.now(UTC)
        minutes_since_update = self._minutes_since_update(vehicle_status)
        interval = self.wakeup_interval(vehicle_status, minutes_since_update)
        if outdated:
            interval = max(interval, self.OUTDATED_WAKEUP_TIMEOUT)
        elif stale:
            # each unanswered wakeup doubles the wait: "charging" can be left over from a car which
            # isn't plugged in anymore, nothing recharges its 12V battery then
            interval = max(interval, self.OUTDATED_WAKEUP_TIMEOUT, minutes_since_update / 2)
        if minutes_since_update <= interval:
            return
        if self._last_wakeup is not None and (now - self._last_wakeup).total_seconds() <= 60 * interval:
            return
        try:
            if self.psacc.remote_client.wakeup(self.vin):
                self._last_wakeup = now
        except RateLimitException as e:
            # expected when the car is woken up too often, no need for a traceback
            logger.warning("Can't wake up %s: %s", self.vin, e)

    def wakeup_interval(self, vehicle_status, minutes_since_update=0):
        """Minutes without news from the charging car before waking it up.

        Half of the estimated time left until the threshold is reached: the car is woken up rarely
        while the threshold is far away and more and more often when it gets close.
        """
        electric = vehicle_status.get_energy('Electric')
        charging_mode = electric.charging.charging_mode
        if isinstance(charging_mode, str) and charging_mode == "Quick":
            min_timeout = self.wakeup_timeout / 2
        else:
            min_timeout = self.wakeup_timeout
        max_timeout = max(min_timeout, self.MAX_WAKEUP_TIMEOUT)
        if self.percentage_threshold >= 100:
            # only a stop hour (or nothing) to enforce: it doesn't depend on the battery level
            return max_timeout
        minutes_to_threshold = self._minutes_to_threshold(electric)
        if minutes_to_threshold is None:
            return min_timeout
        return min(max(min_timeout, (minutes_to_threshold - minutes_since_update) / 2), max_timeout)

    def _minutes_to_threshold(self, electric):
        """Estimated from the speed of the charge; None if it can't be estimated."""
        try:
            level = float(electric.level)
        except (AttributeError, TypeError, ValueError):
            return None
        if level >= 100 or level >= self.stop_level():
            return None
        speed, _ = self._percent_per_minute(electric)
        if speed is None:
            return None
        # the power can still change (and from the remaining time to 100 %, the charge slows down near 100 %, so
        # below the threshold the car charges faster than that): wakeup_interval() only waits for half of it
        return (self.stop_level() - level) / speed

    def __is_approaching_scheduled_time(self, now: datetime):
        try:
            scheduled_hour, scheduled_minute = self.psacc.remote_client.get_charge_hour(self.vin)
        except (AttributeError, TypeError):  # the API didn't send it
            return False
        minutes_passed = now.hour * 60 + now.minute
        scheduled_minute_of_day = scheduled_hour * 60 + scheduled_minute
        return minutes_passed < scheduled_minute_of_day and scheduled_minute_of_day - minutes_passed < 30

    def _advance_stop_hour(self, now: datetime):
        # more than once if no status came in for days: the stop isn't sent once per missed day
        while self._next_stop_hour < now:
            self._next_stop_hour += timedelta(days=1)

    def _stop_if_state_unknown(self, vehicle_status, over_threshold, now: datetime):
        """No status tells whether the car charges, so stop it as if it did: that's harmless if it doesn't.

        At most twice for each time the threshold is passed and once for each stop hour, as the car
        has to be reached each time. charge_now() needs the charge hour of the car not to overwrite
        it: without one, wait for a status (a stop hour stays due until then).
        """
        if not over_threshold:
            self.retry_count = 0
        charging = vehicle_status.get_energy('Electric').charging
        if charging is None or charging.next_delayed_time is None:
            logger.info("Charging status of %s is unknown, can't control its charge", self.vin)
            return
        if self._next_stop_hour is not None and self._next_stop_hour < now:
            self._advance_stop_hour(now)
            logger.info("it's time to stop the charge, if the car is charging")
            self.control_charge_with_ack(False, REASON_STOP_HOUR)
        elif over_threshold and self.retry_count < 2:
            logger.info("Charge threshold is reached, stop the charge if the car is charging")
            self.control_charge_with_ack(False, REASON_LIMIT)

    def process(self):
        now = datetime.now()
        try:
            car = self.psacc.vehicles_list.get_car_by_vin(self.vin)
            vehicle_status = car.status
            if vehicle_status is None:
                logger.info("No status of %s yet, can't control its charge", self.vin)
                return
            status = self._charging_status(vehicle_status)
            level = vehicle_status.get_energy('Electric').level
            outdated = car.status_outdated
            stale = self._charge_status_stale(vehicle_status, status)
            has_threshold = self.percentage_threshold < 100
            estimated = self._follow_status(vehicle_status, status, has_threshold, outdated or stale)
            # An outdated level says nothing: the car may have been driven and plugged in again since
            # (and mqtt reports that charge but no level), so nothing is decided from it until the
            # API answers. It only ever hides a reached threshold, while the car is woken up to fix that.
            hit_threshold = not outdated and not stale and level is not None and (
                level >= self.stop_level() or
                (estimated is not None and estimated >= self.percentage_threshold))
            if status == INPROGRESS:
                logger.info("charging status of %s is %s, battery level: %s%s%s", self.vin, status, level,
                            "" if estimated is None else f" (estimated {estimated:.1f})",
                            " (too old to decide from)" if stale else "")
            self._warn_if_too_old(vehicle_status, status == INPROGRESS and (outdated or stale), outdated, level)
            if self.watch_only:
                self._watch(status, level, estimated, hit_threshold, outdated or stale)
                return
            if status == INPROGRESS:
                self._warn_if_no_login()
                self.force_update(vehicle_status, outdated, stale)
                sent = self._control_limit(level, estimated, hit_threshold, outdated or stale)
                if self._next_stop_hour is not None and not sent:
                    if self._next_stop_hour < now:
                        self._advance_stop_hour(now)
                        logger.info("it's time to stop the charge")
                        self.control_charge_with_ack(False, REASON_STOP_HOUR)
                    else:
                        next_in_second = (self._next_stop_hour - now).total_seconds()
                        if next_in_second < self.psacc.refresh_delay:
                            thread = threading.Timer(next_in_second, self.process)
                            thread.daemon = True
                            thread.start()
            elif status == STOPPED and has_threshold and hit_threshold and self.__is_approaching_scheduled_time(now):
                logger.info("Approaching scheduled charging time, but should not charge. Postponing charge hour!")
                self.force_update(vehicle_status)
                self._postpone_charge_hour(now)
            elif status is None or (outdated and mqtt_charging_status(vehicle_status) is None):
                # with a state from mqtt, newer than the outdated status and not a charge: it isn't unknown
                self._stop_if_state_unknown(vehicle_status, has_threshold and hit_threshold, now)
            else:
                if self._next_stop_hour is not None and self._next_stop_hour < now:
                    self._advance_stop_hour(now)
                self.retry_count = 0
            if status not in (None, INPROGRESS) and not outdated:
                self._charge_ended(status, level)
        except (AttributeError, ValueError):
            logger.exception("Probably can't retrieve all information from API:")
        except BaseException:
            logger.exception("Charge control:")

    def auto_stop_on(self) -> bool:
        """Whether the automatic stop is set: a level under 100 % or a stop hour."""
        return not (self.percentage_threshold >= 100 and self._next_stop_hour is None)

    def _warn_if_no_login(self):
        """A charge to control while PSA refused the login: neither a wake-up nor a stop can be sent. Said once, as
        a warning, until the login works again."""
        if self.psacc.remote_client.login_missing() is not True:
            self._no_login_warned = False
            return
        if self._no_login_warned or not self.auto_stop_on():
            return
        self._no_login_warned = True
        logger.warning("The automatic stop of %s can't work: there is no valid login", self.vin)
        events.record(events.CHARGE_CONTROL, "The automatic stop can't work: there is no valid login with PSA, so "
                      "the car can't be woken up nor its charge stopped. Log in again from the settings page",
                      vin=self.vin, level=logging.WARNING)

    def _warn_if_too_old(self, vehicle_status, too_old, outdated, level):
        """A charge whose level is too old to decide the stop from: said once, as a warning, until a new level
        comes. Nothing else changes: no stop is sent from an estimate (it could stop a charge that is far from the
        limit, or let one pass it), the car is woken up by force_update() as rarely as before, and a stop hour is
        still enforced."""
        if not too_old:
            self._too_old_warned = False
            return
        if self._too_old_warned or (self.percentage_threshold >= 100 and self._next_stop_hour is None):
            return
        self._too_old_warned = True
        updated_at = vehicle_status.get_energy('Electric').updated_at
        since = "an unknown time" if updated_at is None else f"{as_utc(updated_at).astimezone(UTC):%Y-%m-%d %H:%M} UTC"
        why = "the API doesn't answer" if outdated else "the car doesn't send its level"
        known = f"the last level is {level} % from {since}" if level is not None else "no level is known"
        logger.warning("The automatic stop of %s can't decide: %s, %s", self.vin, why, known)
        events.record(events.CHARGE_CONTROL, "Battery level too old for the automatic stop: %s, %s. No stop is sent "
                      "from an estimate, the limit may be passed: the car is woken up now and then and the limit is "
                      "checked again with the next level", why, known, vin=self.vin, level=logging.WARNING)

    def _postpone_charge_hour(self, now):
        """The delayed charge starts soon but the limit is reached: the charge hour goes an hour back."""
        hour = now.hour - 1 if now.hour > 0 else 23
        if self.psacc.remote_client.change_charge_hour(self.vin, hour, 0) is False:
            logger.error("Can't send the new charge hour of %s, the car may start charging", self.vin)
            events.record(events.CHARGE_CONTROL, "The charge hour couldn't be postponed: not sent",
                          vin=self.vin, level=logging.ERROR)

    def _follow_status(self, vehicle_status, status, has_threshold, too_old):
        """The estimated level during a charge (None without one), the levels are forgotten when it ends."""
        if status != INPROGRESS:
            self._level_points = []
            return None
        return None if too_old else self._follow_charge(vehicle_status, has_threshold)

    def _follow_charge(self, vehicle_status, has_threshold):
        """A new status of the charge: keep its level, the estimated level when it's on (else None)."""
        new_level = self._record_level(vehicle_status.get_energy('Electric'))
        if not has_threshold or not self.estimate:
            return None
        if new_level:
            # this charge is recorded too: what it showed so far counts
            self.learn_speed_factor()
        return self.estimated_level(vehicle_status)

    def _control_limit(self, level, estimated, hit_threshold, too_old) -> bool:
        """During a charge: stop it at the limit, again later if the car didn't follow. True if a stop was sent."""
        has_threshold = self.percentage_threshold < 100
        if has_threshold and hit_threshold and self.retry_count < 2:
            logger.info("Charge threshold is reached, stop the charge")
            self.control_charge_with_ack(False, REASON_LIMIT)
            return True
        if has_threshold and hit_threshold and self._late_retry_due(datetime.now(UTC)):
            logger.warning("%s still charges over the threshold, stop the charge again", self.vin)
            self.control_charge_with_ack(False, REASON_LIMIT)
            return True
        if has_threshold and hit_threshold and self.retry_count >= self.MAX_STOP_ATTEMPTS:
            if (self._state or {}).get("phase") != GAVE_UP:
                logger.error("%s still charges at %s %% after %d stops, giving up until the next charge",
                             self.vin, level, self.retry_count)
            self._set_state(GAVE_UP, REASON_LIMIT, f"Still charging at {level} % after {self.retry_count} "
                            "stops: no more until the next charge", logging.ERROR)
        elif not hit_threshold and (has_threshold or self._next_stop_hour is not None):
            self._set_state(WATCHING, REASON_LIMIT if has_threshold else REASON_STOP_HOUR,
                            self._watching_text(level, estimated, too_old))
        return False

    def _watching_text(self, level, estimated, too_old):
        targets = []
        if self.percentage_threshold < 100:
            if self.stop_level() < self.percentage_threshold:
                targets.append(f"at {self.stop_level()} % ({self.stop_margin} % before the limit of "
                               f"{self.percentage_threshold} %)")
            else:
                targets.append(f"at {self.percentage_threshold} %")
        if self._next_stop_hour is not None:
            targets.append(f"at {self._next_stop_hour:%H:%M}")
        text = f"Charging, stops {' or '.join(targets)}: battery {level} %"
        if estimated is not None:
            text += f", about {estimated:.0f} % in {self.lead_minutes():g} min"
        if too_old:
            text += " (the level is too old to decide from, the car is woken up)"
        return text

    def _watch(self, status, level, estimated, hit_threshold, too_old):
        """Remote control is off: what the automatic stop would do, without a command to the car (no stop, no
        wakeup, no change of the charge hour). When it would have stopped is recorded once per charge."""
        if status != INPROGRESS:
            if status is not None and not too_old:
                self._would_stop_noted = False
                if (self._state or {}).get("phase") == WATCHING:
                    self._state = None
            return
        has_threshold = self.percentage_threshold < 100
        if not has_threshold and self._next_stop_hour is None:
            return
        if has_threshold and hit_threshold and not self._would_stop_noted:
            self._would_stop_noted = True
            events.record(events.CHARGE_CONTROL, "Would stop now (battery %s %%%s), not sent: remote control is off",
                          level, "" if estimated is None else f", estimated {estimated:.1f} %", vin=self.vin)
        text = self._watching_text(level, estimated, False)
        if too_old:
            text += " (the level is too old to decide from)"
        elif has_threshold and hit_threshold:
            text += ", the limit is reached"
        self._set_state(WATCHING, REASON_LIMIT if has_threshold else REASON_STOP_HOUR,
                        text + " (remote control is off: watching only, no stop is sent)")

    def _charge_ended(self, status, level):
        """The car doesn't charge anymore: a stop that couldn't be confirmed is now, a charge that ended on its own
        is noted."""
        phase = (self._state or {}).get("phase")
        if phase in (WAITING, UNCONFIRMED, RETRYING, GAVE_UP, NOT_SENT):
            self._set_state(CONFIRMED, message=f"Charge stopped, battery {level} % (status {status})")
        elif phase == WATCHING:
            events.record(events.CHARGE_CONTROL, "Charge ended before the automatic stop: battery %s %% (status %s)",
                          level, status, vin=self.vin)
            self._state = None

    def get_dict(self):
        chd = copy(self.__dict__)
        chd.pop("psacc")
        chd.pop("_last_wakeup")
        for name in ("_last_stop_at", "_level_points", "_speed_factor", "_speed_factor_source", "_state",
                     "_would_stop_noted", "_too_old_warned", "_no_login_warned"):
            chd.pop(name, None)
        chd["auto_stop"] = self.get_state()
        return chd


class ChargeControls(dict):
    _save_lock = threading.Lock()

    def __init__(self, file_name="charge_config.json"):
        self.file_name = file_name
        super().__init__()
        self._config_hash = None

    def save_config(self, force=False):
        with self._save_lock:  # read and write in one go: a slower save must not put older values back
            chd = {}
            charge_control: ChargeControl
            for charge_control in self.values():
                settings = {"percentage_threshold": charge_control.percentage_threshold,
                            "stop_hour": charge_control.get_stop_hour()}
                # only when set: the file stays as it was for those who don't use them
                if charge_control.estimate:
                    settings["estimate"] = True
                if charge_control.stop_margin:
                    settings["stop_margin"] = charge_control.stop_margin
                chd[charge_control.vin] = settings
            config_str = json.dumps(chd, sort_keys=True, indent=4).encode('utf-8')
            new_hash = md5(config_str).hexdigest()
            if force or self._config_hash != new_hash:
                atomic_write(self.file_name, config_str)
                self._config_hash = new_hash
                logger.info("save config change")

    @staticmethod
    def load_config(psacc: PSAClient, name="charge_config.json", watch_only=False):
        """watch_only: without remote control, the charges are followed and estimated, no command is sent."""
        with open(name, "r", encoding="utf-8") as file:
            config_str = file.read()
            chd = json.loads(config_str)
            charge_control_list = ChargeControls(name)
            for vin, params in chd.items():
                charge_control = ChargeControl(psacc, vin, **params)
                charge_control.watch_only = watch_only
                charge_control_list[vin] = charge_control
            return charge_control_list

    def get(self, vin) -> ChargeControl:
        try:
            return self[vin]
        except KeyError:
            pass
        return None

    def init(self):
        for charge_control in self.values():
            charge_control.psacc.info_callback.append(charge_control.process)

    def stop(self):
        for charge_control in self.values():
            if charge_control.process in charge_control.psacc.info_callback:
                charge_control.psacc.info_callback.remove(charge_control.process)
