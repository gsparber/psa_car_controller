"""How the home page shows car status values, kept free of Dash so it can be unit tested.

Adapted from angelangelov88/psa_car_controller (feature/setup-ui, web/view/status_text.py). Values
come in metric; distances and speeds are shown in the unit passed in (see web/units.py).
"""
import math
from datetime import datetime, timezone

from psa_car_controller.common.utils import parse_hour
from psa_car_controller.psacc.application import charge_speed
from psa_car_controller.web import units

PRECOND_STATES = {"Enabled": "On", "Disabled": "Off", "Finished": "Finished", "Failure": "Failed"}
PRECOND_FAILURE_CAUSES = {
    "Defect": "Fault",
    "DoorOpened": "Door open",
    "LowBattery": "Battery too low",
    "LowFuelLevel": "Fuel too low",
    "TooManyUnusedProg": "Too many unused schedules",
    "WindowsRoofOpened": "Window or roof open",
}
IGNITION_ON = ("Start", "StartUp")


def _is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def format_int(value, unit=""):
    """Whole number with thin grouping, e.g. "12 345 km"; "–" when unknown."""
    if not _is_number(value):
        return "–"
    text = f"{round(value):,}".replace(",", " ")
    return f"{text} {unit}".strip()


def format_duration(iso):
    """An ISO 8601 duration from the car ("PT2H10M") as "2 h 10 min"; None when it's zero or unreadable."""
    try:
        parts = parse_hour(iso)
    except (AttributeError, TypeError, ValueError):
        return None
    hours, minutes = parts[0], parts[1]
    if hours and minutes:
        return f"{hours} h {minutes} min"
    if hours:
        return f"{hours} h"
    if minutes:
        return f"{minutes} min"
    return None


def charging_text(plugged, status, remaining):
    """One line for the cable and the charge together. The car's "Disconnected" status only means "not charging":
    it is also reported with the cable in, so `plugged` decides between plugged in and unplugged."""
    if status == "InProgress":
        time_left = format_duration(remaining)
        return f"Charging · full in {time_left}" if time_left else "Charging"
    if status == "Finished":
        return "Charged"
    if status == "Failure":
        return "Charging failed"
    if plugged is True:
        return "Plugged in, not charging"
    if plugged is False:
        return "Unplugged"
    return None


def charge_power_kw(rate_kmh, battery_kwh, level, range_km, kwh_per_km=None):
    """Charging power estimated from the car's charging rate, which is range gained per hour (km/h): times the kWh
    per km of rate learned from the last charges (charge_speed.py), else times the energy a km currently takes
    (battery size x level / range). None when a value is missing or zero."""
    return charge_speed.power_kw(rate_kmh, battery_kwh, level, range_km, kwh_per_km)


def precond_text(status):
    return PRECOND_STATES.get(status)


def precond_failure_text(failure_cause):
    return PRECOND_FAILURE_CAUSES.get(failure_cause, failure_cause)


def car_state_text(ignition, moving, speed_kmh, unit=units.KM):
    """Parked, On or Driving (with the speed when the car gives one)."""
    if _is_number(speed_kmh) and speed_kmh > 0:
        return f"Driving · {round(units.distance(speed_kmh, unit))} {units.speed_label(unit)}"
    if moving is True:
        return "Driving"
    if ignition in IGNITION_ON:
        return "On"
    if ignition is not None:
        return "Parked"
    return None


def format_updated(updated_at, now=None):
    """Local time ("10:12") for today, with the date ("14 Oct 16:52") otherwise. The car's times are UTC."""
    if not isinstance(updated_at, datetime):
        return None
    if updated_at.tzinfo is None:
        updated_at = updated_at.replace(tzinfo=timezone.utc)
    local = updated_at.astimezone()
    today = (now or datetime.now(timezone.utc)).astimezone().date()
    if local.date() == today:
        return f"{local:%H:%M}"
    return f"{local.day} {local:%b %H:%M}"


def format_age(seconds):
    """How old data is ("5 min ago"), None if unknown."""
    if not _is_number(seconds):
        return None
    minutes = int(seconds // 60)
    if minutes < 1:
        return "just now"
    if minutes < 60:
        return f"{minutes} min ago"
    hours = minutes // 60
    if hours < 48:
        return f"{hours} h ago"
    return f"{hours // 24} days ago"


def format_minutes(minutes):
    """A time span in minutes as "2 h 10 min" / "25 min" / "1 h"; "< 1 min" below a minute, None if unknown."""
    if not _is_number(minutes):
        return None
    minutes = round(minutes)
    if minutes < 1:
        return "< 1 min"
    hours, minutes = divmod(minutes, 60)
    if hours and minutes:
        return f"{hours} h {minutes} min"
    return f"{hours} h" if hours else f"{minutes} min"


def auto_stop_eta_text(forecast, now=None):
    """For the charging line: "auto-stop at 80 % in 25 min" from ChargeControl.forecast, None without one."""
    if not isinstance(forecast, dict) or not isinstance(forecast.get("at"), datetime) or \
            not _is_number(forecast.get("limit")):
        return None
    limit = f"{forecast['limit']:g} %"
    left = (forecast["at"] - (now or datetime.now(timezone.utc))).total_seconds() / 60
    if left <= 0:
        return f"auto-stop at {limit} now"
    return f"auto-stop at {limit} in {format_minutes(left)}"


def estimated_level(forecast, now=None):
    """The level the charge is at now by ChargeControl.forecast: the reported level and the speed since it, at
    most the limit (where it stops) and 100; None without a forecast."""
    if not isinstance(forecast, dict) or not isinstance(forecast.get("since"), datetime) or \
            not _is_number(forecast.get("level")) or not _is_number(forecast.get("speed")):
        return None
    minutes = max(((now or datetime.now(timezone.utc)) - forecast["since"]).total_seconds() / 60, 0)
    top = min(forecast["limit"], 100) if _is_number(forecast.get("limit")) else 100
    return min(forecast["level"] + forecast["speed"] * minutes, max(top, forecast["level"]))


MAP_TILE = 256
MAP_ZOOM = 13


def map_tiles(latitude, longitude, zoom=MAP_ZOOM, columns=5, rows=3):
    """The OSM tiles around a position for the map of the home page: (tiles, x, y) with tiles a list of
    (column, row, url) of a columns x rows grid with the position in its middle tile, x and y the pixel of the
    position in that grid. None for a position outside of the map."""
    if not (_is_number(latitude) and _is_number(longitude)) or not (-85 < latitude < 85 and -180 <= longitude <= 180):
        return None
    count = 2 ** zoom
    lat_rad = math.radians(latitude)
    tile_x = (longitude + 180) / 360 * count
    tile_y = (1 - math.asinh(math.tan(lat_rad)) / math.pi) / 2 * count
    first_x, first_y = int(tile_x) - columns // 2, int(tile_y) - rows // 2
    tiles = [(column, row, f"https://tile.openstreetmap.org/{zoom}/{(first_x + column) % count}/{first_y + row}.png")
             for row in range(rows) for column in range(columns) if 0 <= first_y + row < count]
    return tiles, round((tile_x - first_x) * MAP_TILE), round((tile_y - first_y) * MAP_TILE)


def outdated_text(age_seconds):
    """Warning for a status kept because the API stopped answering."""
    age = format_age(age_seconds)
    return f"No new data from the API, last status from {age}" if age else "No new data from the API"


def position(coordinates):
    """(latitude, longitude) from the car's GeoJSON coordinates [longitude, latitude, altitude], or None."""
    try:
        longitude, latitude = coordinates[0], coordinates[1]
    except (IndexError, TypeError):
        return None
    if not (_is_number(latitude) and _is_number(longitude)):
        return None
    return latitude, longitude


def map_link_url(latitude, longitude):
    return f"https://www.google.com/maps/search/?api=1&query={latitude:.6f},{longitude:.6f}"


def privacy_text(state):
    """Note for the car's private mode, None when the car shares its data."""
    if state == "Full":
        return "Private mode is on in the car: position and live data are paused"
    return None
