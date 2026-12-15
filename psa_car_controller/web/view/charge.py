"""Charge page: start/stop, automatic stop (battery limit or time) and the last charges."""
import logging

import dash_bootstrap_components as dbc
from dash import dcc, html
from dash.dependencies import Input, Output, State
from dash.exceptions import PreventUpdate

from psa_car_controller.psacc.application.charging import Charging
from psa_car_controller.psacc.model.car import Cars
from psa_car_controller.web import units
from psa_car_controller.web.app import dash_app
from psa_car_controller.web.view import home, insights_data, ui
from psa_car_controller.common import events
from psa_car_controller.psacc.application.charge_control import ChargeControl, describe_settings
from psa_car_controller.web.view.car_access import PENDING_STORE, action_button, app, auto_stop_busy, \
    auto_stop_line, auto_stop_state, car_select, get_car, is_charging, is_pending, read, \
    remote_hint, remote_ready, watch_only

logger = logging.getLogger(__name__)

CAR_SELECT = "charge-car"
STATUS_DIV = "charge-status"
POLL = "charge-poll"
SETTINGS_DIV = "charge-settings"
AUTO_SWITCH = "charge-auto"
LIMIT = "charge-limit"
STOP_TIME = "charge-stop-time"
SAVED = "charge-saved"
AUTO_FIELDS = "charge-auto-fields"
LIMIT_VALUE = "charge-limit-value"
CLEAR_TIME = "charge-clear-time"
RECENT_DIV = "charge-recent"
ESTIMATE = "charge-estimate"
MARGIN = "charge-margin"
MARGIN_HINT = "charge-margin-hint"
RECENT_COUNT = 1
DEFAULT_LIMIT = 80


def _status(car, pending):
    if car.status is None or not car.has_battery():
        return dbc.Alert("No battery status from the car yet.", color="warning")
    charging_now = is_charging(car)
    auto_stop = auto_stop_state(car.vin)
    by_hand = is_pending(pending, car.vin, "charge", charging_now)
    by_auto_stop = not by_hand and auto_stop_busy(auto_stop)
    waiting = by_hand or by_auto_stop
    label = [dbc.Spinner(size="sm", spinner_class_name="me-2"),
             "Auto-stop: waiting for car…" if by_auto_stop else "Waiting for car…"] if waiting else \
        [html.I(className="bi bi-stop-circle me-2" if charging_now else "bi bi-play-circle me-2"),
         "Stop charging" if charging_now else "Start charging"]
    remote = remote_ready()
    return html.Div([
        # the level, the bar and its details: the same block as on the Car page
        home.battery_block(car, units.current()),
        None if watch_only() else
        action_button("charge", car.vin, label, place="sheet", color="danger" if charging_now else "primary",
                      className="w-100 mt-3 big-button", disabled=waiting or not remote),
        auto_stop_line(auto_stop),
        # watching only: said once, on the Car page under the car
        None if watch_only() else remote_hint(remote),
    ], className="card-block")


def _settings(car):
    chc = read(lambda: app().chc.get(car.vin))
    if chc is None:
        return dbc.Alert(["Automatic stop needs charge control: start PSACC with ", ui.flag("-c"),
                          " (", ui.flag("--charge-control"), ")."], color="secondary")
    stop = chc.get_stop_hour()
    has_stop = bool(stop) and any(stop)
    enabled = chc.percentage_threshold < 100 or has_stop
    limit = chc.percentage_threshold if chc.percentage_threshold < 100 else DEFAULT_LIMIT
    time_value = f"{stop[0]:02d}:{stop[1]:02d}" if has_stop else ""
    # three rows, the switch, the limit (opens its slider), the latest stop time; saved under them
    return html.Div([
        html.Div([
            html.Div(dbc.Switch(id=AUTO_SWITCH, value=enabled, label="Stop automatically", className="mb-0"),
                     className=ui.LIST_ROW_CLASS + " switch-row"),
            dbc.Collapse([
                html.Details([
                    html.Summary([html.Span("Battery limit", className="flex-grow-1"),
                                  html.Strong(id=LIMIT_VALUE, children=ui.percent(limit), className="list-row-value"),
                                  html.I(className="bi bi-chevron-down ms-2 fold-chevron", **{"aria-hidden": "true"})],
                                 className=ui.LIST_ROW_CLASS + " fold-summary limit-summary"),
                    html.Div([
                        html.Label("Battery limit", htmlFor=LIMIT, className="visually-hidden"),
                        dcc.Slider(id=LIMIT, min=50, max=100, step=5, value=limit,
                                   marks={v: f"{v}" for v in range(50, 101, 10)}, allow_direct_input=False),
                    ], className="limit-slider"),
                ], className="fold limit-details"),
                html.Div([
                    html.Label("Latest stop time", htmlFor=STOP_TIME, className="flex-grow-1 mb-0"),
                    dbc.Input(id=STOP_TIME, type="time", debounce=True, value=time_value, className="time-pill"),
                    dbc.Button(html.I(className="bi bi-x-lg"), id=CLEAR_TIME, n_clicks=0, color="link",
                               className="round-button clear-time", title="No stop time"),
                ], className=ui.LIST_ROW_CLASS + " stop-time-row"),
            ], id=AUTO_FIELDS, is_open=enabled),
        ], className="list-group list-grouped"),
        html.Div([html.Small(id=SAVED, className="save-status"),
                  html.Small("Stops at whichever comes first: the limit or the time.", className="ms-1")
                  if has_stop and enabled else None], className="settings-note"),
        html.Small("Watching only: PSACC follows the charge and estimates when it would stop, but sends no stop.",
                   className="remote-hint d-block text-body-secondary mt-2")
        if chc.watch_only else None,
        _advanced(chc),
    ])


def _advanced(chc):
    return html.Details([
        html.Summary("Advanced", className="text-body-secondary"),
        html.Div([
            html.Small("PSACC can only start or stop the charge: when the limit or the stop time is reached, it sends "
                       "“stop”. The car must be reachable, and as it reports its level only every 10-15 minutes "
                       "while charging, the battery may end a few % above the limit. A stop the car doesn't follow "
                       "is sent again.", className="text-body-secondary d-block mb-3"),
            dbc.Switch(id=ESTIMATE, value=chc.estimate, label="Estimate the level between two reports",
                       className="mb-1"),
            html.Small("Stops when the level, estimated from how fast it rose, reaches the limit: closer to it than "
                       "waiting for the next report. How it was estimated is in the debug log.",
                       className="text-body-secondary d-block mb-3"),
            html.Label("Without the estimate, stop earlier by (%)", htmlFor=MARGIN),
            dbc.Input(id=MARGIN, type="number", min=0, max=ChargeControl.MAX_STOP_MARGIN, step=1,
                      value=chc.stop_margin, debounce=True, disabled=chc.estimate, className="margin-input"),
            html.Small(id=MARGIN_HINT, children=_margin_hint(chc.percentage_threshold, chc.stop_margin),
                       className="text-body-secondary d-block mt-1"),
        ], className="pt-2"),
    ], className="mt-3")


def _margin_hint(limit, margin):
    if not limit or limit >= 100 or not margin:
        return "0: stops when the car reports the limit."
    return ["Stops when the car reports ", ui.percent(max(limit - margin, 0)), " or more."]


def _charge_row(charge, currency):
    stop = charge["stop_at"]
    if stop:
        minutes = round((stop - charge["start_at"]).total_seconds() / 60)
        length = f"{minutes // 60} h {minutes % 60:02d}" if minutes >= 60 else f"{minutes} min"
    else:
        length = "in progress"
    start = charge["start_at"]
    when = [ui.local_time(start, f"{start.astimezone():%a %d %b}", "date"), f" · {length}"]
    levels = [ui.fmt(charge['start_level']), " → ", ui.percent(charge['end_level'])]
    price = ui.with_unit(charge["price"], currency, 2)
    # the levels and the day on the left, the energy and its price under each other on the right
    return html.Div([
        html.Div([html.Div(levels), html.Small(when, className="text-body-secondary")],
                 className="flex-grow-1 min-w-0"),
        html.Div([html.Div(ui.with_unit(charge['kw'], "kWh", 1)),
                  html.Small(price, className="text-body-secondary") if price != "–" else None],
                 className="text-end text-nowrap"),
    ], className=ui.LIST_ROW_CLASS + " charge-row")


def _estimated_charge_row(charge):
    """Only the levels are known, and the dates frame the charge: no duration, no energy, no cost."""
    return html.Div([
        html.Div([html.Div([ui.fmt(charge['start_level']), " → ", ui.percent(charge['end_level'])]),
                  html.Small([ui.local_time(charge["start_at"], f"{charge['start_at'].astimezone():%a %d %b}",
                                            "date"), " · between two trips"], className="text-body-secondary")],
                 className="flex-grow-1"),
        html.Span("Estimated", className="badge rounded-pill text-bg-secondary ms-2",
                  title="Not recorded: the battery level rose between two trips"),
    ], className=ui.LIST_ROW_CLASS + " charge-row")


def _estimated_charges(vin):
    try:
        return insights_data.estimated_charge_rows(Charging.get_estimated_chargings(Cars([get_car(vin)])), vin)
    except (IndexError, TypeError, ValueError):
        logger.debug("Can't estimate the charges of %s", vin, exc_info=True)
        return []


def _recent(vin):
    """Last charges only; totals and trends live on the Insights page."""
    charges = [c for c in insights_data.charge_rows(Charging.get_chargings(), vin) if c["start_at"]]
    charges += _estimated_charges(vin)
    if not charges:
        return html.P("No charge recorded yet.", className="text-body-secondary")
    currency = read(lambda: app().config.General.currency, "€")
    recent = sorted(charges, key=lambda c: c["start_at"], reverse=True)[:RECENT_COUNT]
    return html.Div([
        html.Div([_estimated_charge_row(c) if c.get("estimated") else _charge_row(c, currency) for c in recent],
                 className="list-group list-grouped"),
        html.Div(ui.list_row(html.Span("Show all charges", className="text-primary"),
                             href=dash_app.get_relative_path("/activity")), className="list-group list-grouped mt-2"),
    ])


def charge_panel():
    """What the Charge sheet of the Car page shows, its car picker hidden: it follows the one of the page."""
    return [
        car_select(CAR_SELECT, hidden=True),
        dcc.Interval(id=POLL, interval=30 * 1000),
        ui.columns([html.Div(id=STATUS_DIV), ui.section("Automatic stop", [html.Div(id=SETTINGS_DIV)])],
                   [ui.section("Recent charges", [html.Div(id=RECENT_DIV)])]),
    ]


@dash_app.callback(Output(STATUS_DIV, "children"),
                   Input(POLL, "n_intervals"), Input(CAR_SELECT, "value"), Input(PENDING_STORE, "data"))
def refresh_status(_, vin, pending):
    if not vin:
        raise PreventUpdate
    return _status(get_car(vin), pending)


@dash_app.callback(Output(SETTINGS_DIV, "children"), Input(CAR_SELECT, "value"))
def show_settings(vin):
    if not vin:
        raise PreventUpdate
    return _settings(get_car(vin))


@dash_app.callback(Output(RECENT_DIV, "children"), Input(CAR_SELECT, "value"))
def show_recent(vin):
    if not vin:
        raise PreventUpdate
    return _recent(vin)


@dash_app.callback(Output(AUTO_FIELDS, "is_open"), Output(LIMIT_VALUE, "children"),
                   Input(AUTO_SWITCH, "value"), Input(LIMIT, "value"))
def show_limit(enabled, limit):
    return bool(enabled), ui.percent(limit)


@dash_app.callback(Output(STOP_TIME, "value"), Input(CLEAR_TIME, "n_clicks"), prevent_initial_call=True)
def clear_stop_time(n_clicks):
    if not n_clicks:
        raise PreventUpdate
    return ""


def _parse_time(value):
    if not value:
        return None
    hour, minute = (int(part) for part in value.split(":")[:2])
    return [hour, minute]


@dash_app.callback(Output(MARGIN_HINT, "children"), Output(MARGIN, "disabled"),
                   Input(LIMIT, "value"), Input(MARGIN, "value"), Input(ESTIMATE, "value"))
def show_margin(limit, margin, estimate):
    if estimate:
        return "Off while the level is estimated.", True
    return _margin_hint(limit, _parse_margin(margin)), False


def _parse_margin(value):
    """A whole number from 0 to MAX_STOP_MARGIN, None if it isn't one."""
    try:
        margin = float(value)
    except (TypeError, ValueError):
        return None
    if not margin.is_integer() or not 0 <= margin <= ChargeControl.MAX_STOP_MARGIN:
        return None
    return int(margin)


@dash_app.callback(Output(SAVED, "children"), Output(SAVED, "className"),
                   Input(AUTO_SWITCH, "value"), Input(LIMIT, "value"), Input(STOP_TIME, "value"),
                   Input(ESTIMATE, "value"), Input(MARGIN, "value"),
                   State(CAR_SELECT, "value"), prevent_initial_call=True)
# pylint: disable-next=too-many-arguments,too-many-positional-arguments
def save_settings(enabled, limit, stop_time, estimate, margin, vin):
    """Every change is saved right away; "off" is no limit (100 %) and no stop hour, as charge control stores it."""
    chc = read(lambda: app().chc.get(vin))
    if chc is None or limit is None:
        raise PreventUpdate
    try:
        stop = _parse_time(stop_time) if enabled else None
    except ValueError:
        return "Invalid time", "save-status ms-auto text-danger"
    stop_margin = _parse_margin(margin)
    if stop_margin is None:
        return f"Earlier by: 0 to {ChargeControl.MAX_STOP_MARGIN}", "save-status ms-auto text-danger"
    threshold = int(limit) if enabled else 100
    estimate = bool(estimate)
    current_stop = chc.get_stop_hour()
    if threshold == chc.percentage_threshold and stop == (current_stop if current_stop and any(
            current_stop) else None) and estimate == chc.estimate and stop_margin == chc.stop_margin:
        raise PreventUpdate
    chc.percentage_threshold = threshold
    chc.set_stop_hour(stop)
    chc.set_estimate(estimate, stop_margin)
    app().chc.save_config()
    logger.info("charge control of %s: limit %s, stop %s, estimate %s, margin %s", vin, threshold, stop, estimate,
                stop_margin)
    events.record(events.USER, "Web page: automatic stop %s",
                  describe_settings(threshold, stop, estimate, stop_margin), vin=vin)
    return [html.I(className="bi bi-check2 me-1"), "Saved"], "save-status ms-auto saved"
