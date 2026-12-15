"""What happened with the cars as one list, newest first: the events (common/events.py, kept 90 days in info.db), the
recorded trips and the recorded charges. Pure functions, the page is web/view/activity.py."""
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Iterable, List, Optional

from psa_car_controller.common import events

CHARGING, TRIPS, CLIMATE, CHANGES, PROBLEMS, OTHER = "charging", "trips", "climate", "changes", "problems", "other"
FILTERS = {"all": "All", CHARGING: "Charging", TRIPS: "Trips", CLIMATE: "Climate", CHANGES: "Changes",
           PROBLEMS: "Problems"}
RANGES = {7: "7 days", 30: "30 days", 90: "90 days"}

# symbol and tile colour of each kind (ui.icon_tile)
KIND_ICONS = {CHARGING: ("bi-lightning-charge-fill", "green"), TRIPS: ("bi-car-front-fill", "blue"),
              CLIMATE: ("bi-fan", "teal"), CHANGES: ("bi-sliders", "indigo"),
              PROBLEMS: ("bi-exclamation-triangle-fill", "orange"), OTHER: ("bi-broadcast", "gray")}

CLIMATE_WORDS = ("precond", "climate", "air conditioning", "schedule")
CHARGE_WORDS = ("charg", "stop", "limit")


@dataclass(frozen=True)
class Item:
    at: datetime
    kind: str
    title: str
    detail: str = ""
    problem: bool = False
    count: int = 1
    first_at: Optional[datetime] = None


def is_routine(event) -> bool:
    """A status the car answered as asked: nothing happened, it stays in the technical log. Its problems
    (a request that failed, no login) are no routine."""
    return event.category == events.API and not events.is_problem(event) and event.message.startswith("Status: ")


def event_kind(event) -> str:
    """The filter an event belongs to, from its category and words."""
    text = event.message.lower()
    if event.category == events.USER:
        return CLIMATE if any(word in text for word in CLIMATE_WORDS) else CHANGES
    if event.category == events.CHARGE_CONTROL:
        return CHARGING
    if event.category == events.COMMAND:
        if any(word in text for word in CLIMATE_WORDS):
            return CLIMATE
        if any(word in text for word in CHARGE_WORDS):
            return CHARGING
    return OTHER


def event_item(event) -> Item:
    problem = events.is_problem(event)
    title, _, detail = event.message.partition(": ")
    if not detail:
        title, detail = event.message, ""
    source = events.CATEGORIES.get(event.category, event.category)
    detail = " · ".join(part for part in (detail, source) if part)
    return Item(event.at, PROBLEMS if problem else event_kind(event), title, detail, problem, event.count,
                event.first_at)


def _duration(start, end) -> Optional[str]:
    if not start or not end or end <= start:
        return None
    minutes = round((end - start).total_seconds() / 60)
    return f"{minutes // 60} h {minutes % 60:02d}" if minutes >= 60 else f"{minutes} min"


def _number(value, digits=0, unit="") -> Optional[str]:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return None
    return f"{value:,.{digits}f}".replace(",", " ") + (f" {unit}" if unit else "")


def charge_item(charge, currency="€") -> Optional[Item]:
    start = charge.get("start_at")
    if start is None:
        return None
    levels = f"{_number(charge.get('start_level')) or '–'} → {_number(charge.get('end_level')) or '–'} %"
    if charge.get("stop_at") is None:
        return Item(start, CHARGING, "Charging", " · ".join([levels, "in progress"]))
    parts = [levels, _duration(start, charge.get("stop_at")), _number(charge.get("kw"), 1, "kWh"),
             _number(charge.get("price"), 2, currency)]
    return Item(start, CHARGING, "Charged", " · ".join(part for part in parts if part))


def trip_item(trip, distance_unit="km", consumption_unit="kWh/100km") -> Optional[Item]:
    start = trip.get("start_at")
    if start is None:
        return None
    parts = [_number(trip.get("distance"), 1, distance_unit), _duration(start, trip.get("end_at")),
             _number(trip.get("consumption_km"), 1, consumption_unit)]
    return Item(start, TRIPS, "Estimated trip" if trip.get("estimated") else "Trip",
                " · ".join(part for part in parts if part))


def _aware(date):
    if isinstance(date, datetime) and date.tzinfo is None:
        return date.replace(tzinfo=timezone.utc)
    return date


def build(event_list: Iterable, trips: Iterable[dict] = (), charges: Iterable[dict] = (), *, days: int = 7,
          kind: str = "all", now: Optional[datetime] = None, currency: str = "€", distance_unit: str = "km",
          consumption_unit: str = "kWh/100km") -> List[Item]:
    # pylint: disable=too-many-arguments
    """The items of the last days, newest first, only the kind asked for ("all" for every one)."""
    now = now or datetime.now(timezone.utc)
    since = now - timedelta(days=days)
    items = [event_item(event) for event in event_list if not is_routine(event)]
    items += [item for item in (trip_item({**trip, "start_at": _aware(trip.get("start_at")),
                                           "end_at": _aware(trip.get("end_at"))}, distance_unit, consumption_unit)
                                for trip in trips) if item]
    items += [item for item in (charge_item({**charge, "start_at": _aware(charge.get("start_at")),
                                             "stop_at": _aware(charge.get("stop_at"))}, currency)
                                for charge in charges) if item]
    items = [item for item in items if item.at >= since]
    if kind == PROBLEMS:
        items = [item for item in items if item.problem]
    elif kind != "all":
        items = [item for item in items if item.kind == kind]
    return sorted(items, key=lambda item: item.at, reverse=True)


def latest_problem(items: Iterable[Item], now: Optional[datetime] = None,
                   hours: float = events.PROBLEM_HOURS) -> Optional[Item]:
    now = now or datetime.now(timezone.utc)
    return next((item for item in items if item.problem and (now - item.at).total_seconds() <= hours * 3600), None)


def as_csv(items: Iterable[Item]) -> str:
    """For the download: one line per item, oldest first, times in UTC."""
    def cell(text):
        text = str(text)
        # a spreadsheet must not read a text as a formula
        if text[:1] in ("=", "+", "-", "@"):
            text = "'" + text
        return '"' + text.replace('"', '""') + '"' if any(c in text for c in ',"\n') else text

    lines = ["time,kind,title,detail,problem,count"]
    for item in sorted(items, key=lambda item: item.at):
        lines.append(",".join(cell(value) for value in (
            item.at.astimezone(timezone.utc).isoformat(timespec="seconds"), item.kind, item.title, item.detail,
            "yes" if item.problem else "", item.count)))
    return "\n".join(lines) + "\n"
