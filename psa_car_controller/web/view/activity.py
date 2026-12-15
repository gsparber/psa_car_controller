"""Activity page: what happened with the cars, newest first and grouped by day. Charges, trips, climate, changes made
in the app or through the API, and the problems (warnings, errors, commands that couldn't be sent) on top.

The events are kept 90 days in info.db (common/event_store.py); the technical log stays on /log."""
import logging
import re
from datetime import datetime, timedelta, timezone

from dash import dcc, html
from dash.dependencies import Input, Output, State
from dash.exceptions import PreventUpdate

from psa_car_controller.common import events
from psa_car_controller.psacc.application.charging import Charging
from psa_car_controller.web import units
from psa_car_controller.web.app import dash_app
from psa_car_controller.web.view import activity_data, insights, insights_data, ui
from psa_car_controller.web.view.car_access import app, read

logger = logging.getLogger(__name__)

PATH = "/activity"
KIND = "activity-kind"
RANGE = "activity-range"
CONTENT = "activity-content"
PROBLEM = "activity-problem"
POLL = "activity-poll"
DOWNLOAD = "activity-download"
DOWNLOAD_BUTTON = "activity-download-button"
MAX_ROWS = 300
RECENT = "activity-recent"
RECENT_POLL = "activity-recent-poll"
RECENT_COUNT = 12
RECENT_KIND = "activity-recent-kind"
RECENT_DOWNLOAD = "activity-recent-download"
RECENT_DOWNLOAD_BUTTON = "activity-recent-download-button"


def _trips(unit):
    try:
        return insights._trips(unit)  # pylint: disable=protected-access
    except Exception:  # pylint: disable=broad-except
        logger.debug("No trips for the activity", exc_info=True)
        return []


def _charges():
    try:
        return insights_data.charge_rows(Charging.get_chargings())
    except Exception:  # pylint: disable=broad-except
        logger.debug("No charges for the activity", exc_info=True)
        return []


def items(days=7, kind="all", now=None):
    unit = units.current()
    now = now or datetime.now(timezone.utc)
    since = now - timedelta(days=days)
    return activity_data.build(events.EVENTS.history(since), _trips(unit), _charges(), days=days, kind=kind,
                               now=now, currency=read(lambda: app().config.General.currency, "€"),
                               distance_unit=units.distance_label(unit),
                               consumption_unit=units.consumption_label(unit))


def _when(item):
    when = ui.local_time(item.at, f"{item.at.astimezone():%H:%M}", "time")
    if item.count > 1 and item.first_at:
        return [ui.local_time(item.first_at, f"{item.first_at.astimezone():%H:%M}", "time"), "–", when,
                f" · {item.count}×"]
    return [when]


NUMBER = re.compile(r"(?<![/\w.])\d{1,3}(?: \d{3})*(?:\.\d+)?(?![\w.])")


def _local_numbers(text):
    """The numbers of a charge or a trip (activity_data._number: "1 234.5") as the browser writes them; the text
    stays as it is for Export CSV. Not for events: their texts hold versions, dates and the like."""
    parts, last = [], 0
    for match in NUMBER.finditer(text):
        raw = match.group().replace(" ", "")
        digits = len(raw.split(".")[1]) if "." in raw else 0
        parts += [text[last:match.start()], ui.fmt(float(raw), digits)]
        last = match.end()
    return [part for part in parts + [text[last:]] if part != ""]


def _row(item):
    """A timeline, a small dot in the colour of the kind on a line, the title and its time, the detail."""
    icon, color = activity_data.KIND_ICONS.get(item.kind, activity_data.KIND_ICONS[activity_data.OTHER])
    title = [item.title, html.Span("Problem", className="badge rounded-pill status-badge status-warn ms-2")
             if item.problem else None]
    detail = item.detail or None
    if detail and item.kind in (activity_data.CHARGING, activity_data.TRIPS):
        detail = _local_numbers(detail)
    return html.Div([
        html.Span(html.I(className=f"bi {icon}"), className=f"timeline-dot tile-{color}", **{"aria-hidden": "true"}),
        html.Div([
            html.Div([html.Span(title, className="timeline-title"),
                      html.Span(_when(item), className="activity-time")], className="timeline-head"),
            html.Div(detail, className="timeline-detail") if detail else None,
        ], className="timeline-text"),
    ], className="list-group-item timeline-row")


def _day_title(day, today):
    if day == today:
        return "Today"
    if (today - day).days == 1:
        return "Yesterday"
    return f"{day:%a %d %b}"


def render(item_list, today=None):
    if not item_list:
        return html.P("Nothing in this range yet.", className="text-body-secondary")
    today = today or datetime.now().astimezone().date()
    by_day = {}
    for item in item_list[:MAX_ROWS]:
        by_day.setdefault(item.at.astimezone().date(), []).append(_row(item))
    sections = [ui.section(_day_title(day, today), [ui.list_group(rows, "activity-list timeline")],
                           extra=html.Span(f"{len(rows)} event{'' if len(rows) == 1 else 's'}",
                                           className="section-count"))
                for day, rows in by_day.items()]
    if len(item_list) > MAX_ROWS:
        sections.append(html.Small(f"The newest {MAX_ROWS} of {len(item_list)}. Export CSV has all of them.",
                                   className="text-body-secondary d-block mt-2"))
    return sections


def problem_note(item_list, now=None):
    """The newest problem of the last 24 hours, on top of the page; None without one."""
    problem = activity_data.latest_problem(item_list, now)
    if problem is None:
        return None
    return html.Div([
        html.Span(html.I(className="bi bi-exclamation-triangle-fill"), className="problem-note-icon",
                  **{"aria-hidden": "true"}),
        html.Div([html.Strong([problem.title, " · ", *_when(problem)]),
                  html.Div(problem.detail, className="small") if problem.detail else None],
                 className="flex-grow-1 min-w-0"),
    ], className="problem-note", role="status")


def get_activity_layout():
    return html.Div([
        ui.back_link("Settings", dash_app.get_relative_path("/config")),
        html.Div([ui.page_title("Activity", "Kept for 90 days, also through restarts"),
                  html.Button([html.I(className="bi bi-download me-2"), "Export CSV"], id=DOWNLOAD_BUTTON,
                              n_clicks=0, className="btn btn-outline-secondary btn-sm ms-auto export-button")],
                 className="d-flex align-items-start"),
        ui.period_chips(KIND, activity_data.FILTERS, "all", scroll=True),
        ui.period_chips(RANGE, {str(days): label for days, label in activity_data.RANGES.items()}, "7"),
        html.Div(id=PROBLEM),
        dcc.Interval(id=POLL, interval=30 * 1000),
        dcc.Download(id=DOWNLOAD),
        html.Div(id=CONTENT, className="activity-content"),
        ui.list_group([ui.list_row("Technical log", icon="bi-journal-text", color="gray",
                                   sub="Everything PSACC writes, for troubleshooting",
                                   href=dash_app.get_relative_path("/log"))], "mt-4"),
    ], className="page")


def _days(value):
    try:
        days = int(value)
    except (TypeError, ValueError):
        return 7
    return days if days in activity_data.RANGES else 7


@dash_app.callback(Output(CONTENT, "children"), Output(PROBLEM, "children"),
                   Input(KIND, "value"), Input(RANGE, "value"), Input(POLL, "n_intervals"))
def show_activity(kind, days, _):
    kind = kind if kind in activity_data.FILTERS else "all"
    item_list = items(_days(days), kind)
    return render(item_list), problem_note(item_list if kind in ("all", activity_data.PROBLEMS) else items(1))


@dash_app.callback(Output(DOWNLOAD, "data"), Input(DOWNLOAD_BUTTON, "n_clicks"), State(KIND, "value"),
                   State(RANGE, "value"), prevent_initial_call=True)
def download(n_clicks, kind, days):
    if not n_clicks:
        raise PreventUpdate
    kind = kind if kind in activity_data.FILTERS else "all"
    return {"content": activity_data.as_csv(items(_days(days), kind)), "filename": "psacc-activity.csv",
            "type": "text/csv"}


def recent_column():
    """The column of the newest entries next to the settings on a big screen: its filters and Export CSV,
    filled by show_recent. Phones reach the whole list through the Activity row."""
    return html.Aside([
        html.Div([html.H2("Activity", className="section-title mb-0"),
                  html.Button([html.I(className="bi bi-download me-1"), "Export CSV"], id=RECENT_DOWNLOAD_BUTTON,
                              n_clicks=0, className="btn btn-link btn-sm ms-auto"),
                  dcc.Link("Show all", href=dash_app.get_relative_path(PATH), className="small")],
                 className="d-flex align-items-center gap-2"),
        ui.period_chips(RECENT_KIND, activity_data.FILTERS, "all", scroll=True),
        dcc.Interval(id=RECENT_POLL, interval=30 * 1000),
        dcc.Download(id=RECENT_DOWNLOAD),
        html.Div(id=RECENT, role="feed", **{"aria-label": "Newest activity"}),
    ], className="settings-activity d-none d-lg-block", **{"aria-label": "Activity"})


@dash_app.callback(Output(RECENT, "children"), Input(RECENT_POLL, "n_intervals"), Input(RECENT_KIND, "value"))
def show_recent(_, kind="all"):
    newest = items(days=7, kind=kind or "all")[:RECENT_COUNT]
    if not newest:
        return html.P("Nothing in the last 7 days.", className="text-body-secondary")
    # one flat list: a list in the children list is no component for React
    return [problem_note(newest), *render(newest)]


@dash_app.callback(Output(RECENT_DOWNLOAD, "data"), Input(RECENT_DOWNLOAD_BUTTON, "n_clicks"),
                   State(RECENT_KIND, "value"), prevent_initial_call=True)
def download_recent(n_clicks, kind):
    if not n_clicks:
        raise PreventUpdate
    kind = kind if kind in activity_data.FILTERS else "all"
    return {"content": activity_data.as_csv(items(90, kind)), "filename": "psacc-activity.csv", "type": "text/csv"}


CAR_FEED = "activity-car"
CAR_FEED_POLL = "activity-car-poll"
CAR_FEED_COUNT = 5


def car_column():
    """The newest few under Charging and Climate on the Car page of a big screen."""
    return html.Section([
        html.Div([html.H2("Activity", className="section-title mb-0"),
                  dcc.Link("All", href=dash_app.get_relative_path(PATH), className="small")],
                 className="d-flex align-items-center justify-content-between"),
        dcc.Interval(id=CAR_FEED_POLL, interval=60 * 1000),
        html.Div(id=CAR_FEED, role="feed", **{"aria-label": "Newest activity"}),
    ], className="car-activity d-none d-lg-block", **{"aria-label": "Activity"})


@dash_app.callback(Output(CAR_FEED, "children"), Input(CAR_FEED_POLL, "n_intervals"))
def show_car_feed(_):
    newest = items(days=7)[:CAR_FEED_COUNT]
    if not newest:
        return html.P("Nothing in the last 7 days.", className="text-body-secondary small")
    return ui.list_group([_row(item) for item in newest], "activity-list timeline")
