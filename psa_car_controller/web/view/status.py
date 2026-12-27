"""Status page: at a glance whether psacc works and whether PSA answers. One sentence on top with what to do, then a
row per part. Only what psacc already knows from its normal requests (status_data.py): opening or refreshing it sends
nothing to PSA and wakes no car."""
from datetime import datetime, timezone

import dash_bootstrap_components as dbc
from dash import dcc, html
from dash.dependencies import Input, Output

from psa_car_controller.web.app import dash_app
from psa_car_controller.web.view import status_data, status_text, ui
from psa_car_controller.web.view.car_access import app

PATH = status_data.STATUS_PATH
CONTENT = "status-content"
POLL = "status-poll"
POLL_MS = 30 * 1000

ALERT_COLOR = {status_data.OK: "success", status_data.WARN: "warning", status_data.ERROR: "danger",
               status_data.OFF: "secondary", status_data.UNKNOWN: "secondary"}
ALERT_ICON = {status_data.OK: "bi-check-circle-fill", status_data.WARN: "bi-cloud-slash-fill",
              status_data.ERROR: "bi-exclamation-octagon-fill", status_data.OFF: "bi-dash-circle",
              status_data.UNKNOWN: "bi-hourglass-split"}
ROW_ICON = {"psacc": ("bi-cpu-fill", "indigo"), "login": ("bi-person-circle", "blue"),
            "login_server": ("bi-shield-lock-fill", "teal"), "api": ("bi-cloud-fill", "blue"),
            "mqtt": ("bi-broadcast", "green")}


def _when(row: status_data.Row, now: datetime):
    if row.when is None:
        return None
    when = row.when if row.when.tzinfo else row.when.replace(tzinfo=timezone.utc)
    age = status_text.format_age(max(0.0, (now - when).total_seconds()))
    # the time today, with the date otherwise
    shown = ui.local_time(when, status_text.format_updated(when, now), "updated")
    return [f"{row.when_label} ", shown, f" · {age}" if age else None]


def _row(row: status_data.Row, now: datetime):
    icon, color = ROW_ICON.get(row.key, ("bi-car-front-fill", "blue"))
    when = _when(row, now)
    sub = ([html.Span(when, className="status-when d-block")] if when else []) + \
        ([html.Span(row.detail, className="d-block")] if row.detail else [])
    # the state next to the title: on a phone the detail below gets the whole width
    title = html.Span([html.Span(row.title, className="me-2"), ui.status_badge(row.state, row.level)],
                      className="status-title")
    return ui.list_row(title, icon=icon, color=color, sub=sub or None, row_id=f"status-row-{row.key}")


def summary(overview: status_data.Overview):
    level = overview.level
    action = None
    if overview.action:
        text, path = overview.action
        action = [" ", html.Strong(dcc.Link(text + ".", href=dash_app.get_relative_path(path),
                                            className="alert-link"))]
    # read out when it changes on the next poll
    return html.Div(dbc.Alert([html.I(className=f"bi {ALERT_ICON[level]} me-2", **{"aria-hidden": "true"}),
                               html.Strong(overview.sentence), *(action or [])],
                              color=ALERT_COLOR[level], className="status-summary"), role="status")


def render(overview: status_data.Overview, now=None):
    now = now or datetime.now(timezone.utc)
    return [summary(overview),
            ui.list_group([_row(row, now) for row in overview.rows], class_name="status-rows")]


def third_party():
    return ui.section("Third-party view", [ui.list_group([
        ui.list_row("Enode status", icon="bi-box-arrow-up-right", color="gray",
                    sub="Whether apps reach the APIs of car makers, PSA included. Opens status.enode.com, which psacc "
                        "itself never asks.", href=status_data.ENODE_STATUS_URL, external=True),
    ])])


def get_status_layout():
    return html.Div([
        ui.back_link("Settings", dash_app.get_relative_path("/config")),
        ui.page_title("Status", "From psacc's own requests: this page asks PSA nothing"),
        dcc.Interval(id=POLL, interval=POLL_MS),
        html.Div(render(status_data.build(app())), id=CONTENT, className="page-section"),
        third_party(),
    ], className="page status-page")


@dash_app.callback(Output(CONTENT, "children"), Input(POLL, "n_intervals"), prevent_initial_call=True)
def refresh(_):
    return render(status_data.build(app()))
