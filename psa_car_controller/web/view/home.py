"""Home page: the car at a glance plus the remote actions, laid out for phones first."""
import logging
from datetime import datetime, timezone

import dash_bootstrap_components as dbc
from dash import dcc, html
from dash.dependencies import Input, Output
from dash.exceptions import PreventUpdate

from psa_car_controller.psa import precond_programs
from psa_car_controller.psacc.application import charge_speed
from psa_car_controller.psacc.application.vehicle_picture import get_vehicle_picture
from psa_car_controller.psacc.model.car import Car
from psa_car_controller.psacc.model.car_status import status_age_seconds, status_updated_at
from psa_car_controller.psacc.repository.db import Database
from psa_car_controller.web import units
from psa_car_controller.web.app import dash_app
from psa_car_controller.web.view import status_data, status_text, ui
from psa_car_controller.web.view.car_access import PENDING_STORE, action_button, app, auto_stop_busy, \
    auto_stop_state, car_select, charge_start_of, forecast_of, get_car, is_charging, is_pending, is_preconditioning, \
    maintenance, read, remote_hint, remote_off_badge, remote_off_hidden, remote_ready, watch_only
from psa_car_controller.web.view.climate import current_programs

logger = logging.getLogger(__name__)

POLL_MS = 30 * 1000

CAR_SELECT = "home-car"
STATUS_DIV = "home-status"
POLL = "home-poll"


def _auto_stop_limit(car: Car):
    """The level the automatic stop ends the charge at (the mark on the bar), None without one."""
    chc = read(lambda: app().chc.get(car.vin))
    limit = getattr(chc, "percentage_threshold", None)
    return limit if isinstance(limit, (int, float)) and 0 < limit < 100 else None


def _clock(date):
    return ui.local_time(date, f"{date.astimezone():%H:%M}", "time")


def charge_times(car, charging_now, now=None):
    """The row under the bar: since when and from which level it charges, the latest stop time, when the climate
    has the car ready next. What isn't known is left out; None when nothing is."""
    parts = []
    if charging_now:
        start = charge_start_of(car.vin)
        if start:
            parts.append((None, ["from ", ui.percent(start[1]), " · ", _clock(start[0])]))
    stop = read(lambda: app().chc.get(car.vin).get_stop_hour())
    if stop and any(stop):
        parts.append((None, f"latest stop {stop[0]:02d}:{stop[1]:02d}"))
    now = now or datetime.now().astimezone()
    ready = precond_programs.next_start(read(lambda: current_programs(car)), now)
    if ready:
        day = "" if ready.date() == now.date() else f" {ready:%a}"
        parts.append((None, html.Span(f"depart {ready:%H:%M}{day}", className="time-depart")))
    return ui.time_row(parts)


def _picture_url(car: Car):
    """The URL of the picture of the car, None while it isn't downloaded (it's then fetched in the background)."""
    pictures = get_vehicle_picture(app().myp)
    if pictures.get_cached(car.vin):
        return dash_app.get_relative_path(f"/vehicle_picture/{car.vin}")
    pictures.fetch_in_background(car.vin)
    return None


def _car_map(car: Car, picture):
    """A small OSM map around the car, the picture of the car as the pin in its middle; None without a position."""
    pos = status_text.position(read(lambda: car.status.last_position.geometry.coordinates))
    # 7 x 7 tiles (1792 px): the map stays filled behind the panel of a phone and in the column of a big screen
    grid = status_text.map_tiles(*pos, columns=7, rows=7) if pos else None
    if grid is None:
        return None
    tiles, x, y = grid
    pin = html.Img(src=picture, alt="") if picture else html.I(className="bi bi-car-front-fill")
    return html.Div([
        # the tile grid is moved so that the position of the car is in the middle of the map
        html.Div([html.Img(src=url, alt="", draggable="false",
                           style={"left": f"{column * status_text.MAP_TILE}px",
                                  "top": f"{row * status_text.MAP_TILE}px"})
                  for column, row, url in tiles],
                 className="car-map-tiles", style={"marginLeft": f"{-x}px", "marginTop": f"{-y}px"}),
        # only the car opens the position in a map app: a tap anywhere else on the map does nothing
        html.A(pin, href=status_text.map_link_url(*pos), target="_blank", rel="noopener",
               className="car-map-pin" + (" with-picture" if picture else ""),
               title="Open the position of the car in a map",
               **{"aria-label": f"Open where {car.label or 'the car'} is in a map"}),
        html.Small("© OpenStreetMap", className="car-map-credit"),
    ], className="car-map")


def _picture(car: Car):
    """The map with the car on it, else the picture of the car, else None."""
    picture = _picture_url(car)
    car_map = _car_map(car, picture)
    if car_map is not None:
        return car_map
    return html.Img(src=picture, alt=car.label or "Car", className="car-picture") if picture else None


def _updated(updated_at, age_seconds):
    """When the car last sent its data ("car reported 10:12 (5 min ago)"), None without a date.

    Not when PSACC last asked: a parked car sends nothing new for days while PSA answers every refresh."""
    text = status_text.format_updated(updated_at)
    if text is None:
        return None
    age = status_text.format_age(age_seconds)
    return html.Span(["car reported ", ui.local_time(updated_at, text, "updated"), f" ({age})" if age else ""],
                     title="When the car last sent its data to Stellantis")


def checked_line(vin, sidebar=False):
    """When PSA last answered with a status ("checked 5 min ago"), None while it never did."""
    last_success = read(lambda: app().myp.status_requests(vin).last_success)
    if not isinstance(last_success, datetime):
        return None
    if sidebar:
        return html.Div(["Last check ", _clock(last_success)])
    age = status_text.format_age((datetime.now(timezone.utc) - last_success).total_seconds())
    return html.Span(f"checked {age}", title="When PSACC last got the status from Stellantis") if age else None


def _state_line(car: Car, unit):
    """("Parked", the time of the report) for the pill on the map and the title of the big screen."""
    state = status_text.car_state_text(read(lambda: car.status.ignition.type), read(car.status.is_moving),
                                       read(lambda: car.status.kinetic.speed), unit)
    updated = status_updated_at(car.status)
    when = ui.local_time(updated, f"{updated.astimezone():%H:%M}", "time") if isinstance(updated, datetime) else None
    parts = [part for part in (state, when) if part]
    return [piece for part in parts for piece in (" · ", part)][1:]


def _refresh(car: Car, remote):
    return None if watch_only() else \
        action_button("refresh", car.vin, [html.I(className="bi bi-arrow-clockwise", **{"aria-hidden": "true"}),
                                           html.Span("Refresh", className="visually-hidden")],
                      color="link", className="round-button", disabled=not remote,
                      title="Ask the car for a fresh status")


def _stage(car: Car, remote, unit):
    """The top of the page on phones: the map over the whole width, the car in its middle, its name, state and the
    refresh floating on it. Without a position the picture of the car, else an empty stage."""
    picture = _picture(car)
    multiple = len(read(lambda: app().myp.vehicles_list, [])) > 1
    pill = html.Div([
        html.Div([
            html.Span(car.label or car.vin, className="car-pill-name text-truncate"),
            html.I(className="bi bi-chevron-down car-pill-chevron", **{"aria-hidden": "true"}) if multiple else None,
            html.Span(_state_line(car, unit), className="car-pill-state"),
        ], className="car-pill"),
        _refresh(car, remote),
    ], className="car-float")
    # the pill next to the map, not in it: the map is fixed on phones, the pill has to stay over the panel
    return [html.Div(picture, className="car-stage" + (" with-map" if "car-map" in (
        getattr(picture, "className", "") or "").split() else " with-picture" if picture is not None else "")), pill]


def _charging_line(car: Car, elec):
    """(left, right) of the line under the bar: the state of the charge ("Charging 7.2 kW"), what the car says."""
    text = status_text.charging_text(read(lambda: elec.charging.plugged), read(lambda: elec.charging.status),
                                     read(lambda: elec.charging.remaining_time))
    state, _, details = (text or "").partition(" · ")
    if not is_charging(car):
        # unplugged is the usual case: nothing; the other states as a badge next to the range
        return (None, None) if state == "Unplugged" else (ui.charge_badge(state) or state or None, None)
    power = status_text.charge_power_kw(read(lambda: elec.charging.charging_rate), car.battery_power,
                                        elec.level, elec.autonomy,
                                        charge_speed.kwh_per_rate_km(car.vin, car.battery_power))
    left = html.Span([html.I(className="bi bi-lightning-charge-fill me-1", **{"aria-hidden": "true"}), "Charging",
                      *([" ", *ui.power(power)] if power else [])], className="charging-now")
    return left, details or None


# room in percent of the bar a note under it needs: closer notes leave the later one out
NOTE_ROOM = 24


def bar_notes(start_level, limit, forecast, estimate, now=None):
    """The words under the bar while charging: the level it started at under its mark, the time left to the stop
    under the limit, the time to 100 % at the end when there is room. [] without a forecast."""
    if not isinstance(forecast, dict):
        return []
    now = now or datetime.now(timezone.utc)
    notes = []
    if isinstance(start_level, (int, float)) and isinstance(limit, (int, float)) and limit - start_level >= NOTE_ROOM:
        notes.append((start_level, ui.percent(start_level)))
    at = forecast.get("at")
    if isinstance(limit, (int, float)) and limit < 100 and isinstance(at, datetime):
        left = status_text.format_minutes((at - now).total_seconds() / 60)
        notes.append((limit, f"in {left}" if left and left != "< 1 min" else "now"))
    speed = forecast.get("speed")
    level = estimate if isinstance(estimate, (int, float)) else forecast.get("level")
    room = not isinstance(limit, (int, float)) or 100 - limit >= NOTE_ROOM
    if room and isinstance(speed, (int, float)) and speed > 0 and isinstance(level, (int, float)) and level < 100:
        notes.append(("end", ["100 % in ", status_text.format_minutes((100 - level) / speed)]))
    return notes


def battery_block(car: Car, unit):
    """The level, the bar and its details: the same on the Car page and in the Charging sheet."""
    elec = car.status.get_energy("Electric")
    charging_now = is_charging(car)
    forecast = forecast_of(car.vin) if charging_now else None
    estimate = status_text.estimated_level(forecast)
    start = charge_start_of(car.vin) if charging_now else None
    limit = _auto_stop_limit(car)
    start_level = start[1] if start else None
    left, right = _charging_line(car, elec)
    # not charging: the cable (plugged in, charged, failed) next to the range; charging: the line under the bar
    badge, left = (None, left) if charging_now else (left, None)
    reported = read(lambda: elec.updated_at)
    age = status_text.format_age((datetime.now(timezone.utc) - reported).total_seconds()) \
        if isinstance(reported, datetime) and reported.tzinfo else None
    return html.Div([
        ui.level_block(elec.level, elec.autonomy, unit, limit, charging_now, estimate=estimate, start=start_level,
                       notes=bar_notes(start_level, limit, forecast, estimate), reported=age, badge=badge),
        html.Div([html.Span(left), html.Span(right)], className="status-line") if left or right else None,
        charge_times(car, charging_now),
    ], className="battery-block")


def _hero(car: Car, _remote=None):
    """The state of the car: on phones the panel under the map, on a big screen the left column."""
    fuel = car.status.get_energy("Fuel")
    unit = units.current()
    level = battery_block(car, unit) if car.has_battery() else \
        ui.level_block(fuel.level, fuel.autonomy, unit, name="Fuel")
    return html.Div([
        # the title of the big screen, where the map has a column of its own
        html.Div([html.H1("Car", className="car-title"), html.Span(_state_line(car, unit), className="car-when"),
                  remote_off_badge()], className="car-head"),
        level,
        html.Div(["Fuel ", ui.percent(fuel.level), " · ", *ui.distance(fuel.autonomy, unit)],
                 className="status-line") if car.is_hybrid() else None,
        *_report_lines(car),
    ], className="home-hero")


def report_line(car: Car):
    """When the car reported and PSACC last asked: quiet, at the end of the panel; the warnings stay under the bar."""
    return html.Div([html.Div(_updated(status_updated_at(car.status), status_age_seconds(car.status))),
                     checked_line(car.vin)],
                    className="small text-body-secondary hero-subtitle report-line")


def _report_lines(car: Car):
    """The warnings about the report: outdated, private mode."""
    age = status_age_seconds(car.status)
    privacy = status_text.privacy_text(read(lambda: car.status.privacy.state))
    return [
        html.Div([html.I(className="bi bi-exclamation-triangle-fill me-1", **{"aria-hidden": "true"}),
                  status_text.outdated_text(age), " · ", _status_link("Why?")],
                 className="status-outdated small") if car.status_outdated else None,
        html.Div([html.I(className="bi bi-incognito me-1"), privacy],
                 className="text-body-secondary small privacy-line") if privacy else None,
    ]


def _tiles(car: Car, remote, pending):
    """The one command of the page: start or stop the charge; the climate is in its sheet. Watching
    only: no button, the hint says why."""
    button = None
    if car.has_battery() and not watch_only():
        charging_now = is_charging(car)
        auto_stop = auto_stop_state(car.vin)
        by_hand = is_pending(pending, car.vin, "charge", charging_now)
        by_auto_stop = not by_hand and auto_stop_busy(auto_stop)
        label = [dbc.Spinner(size="sm", spinner_class_name="me-2"),
                 "Auto-stop: waiting for car…" if by_auto_stop else "Waiting for car…"] if by_hand or by_auto_stop \
            else [html.I(className="bi bi-stop-circle-fill me-2" if charging_now else "bi bi-play-circle-fill me-2"),
                  "Stop charging" if charging_now else "Start charging"]
        button = action_button("charge", car.vin, label, className="big-button w-100 home-action" +
                               (" stop" if charging_now else ""), color="danger" if charging_now else "primary",
                               disabled=not remote or by_hand or by_auto_stop)
    climate_on = is_preconditioning(car)
    if watch_only():
        badge = _climate_on_badge() if climate_on else None
        if remote_off_hidden():
            return html.Div(badge, className="home-actions watch-only") if badge else None
        # the badge, one quiet line why; the flags that start it are in Settings
        return html.Div([remote_off_badge(), badge,
                         html.Small("PSACC only watches the car, it sends no commands.",
                                    className="text-body-secondary")], className="home-actions watch-only")
    return html.Div([button, _climate_stop(car, remote, pending) if climate_on else None, remote_hint(remote)],
                    className="home-actions")


def _climate_on_badge():
    return html.Span([html.I(className="bi bi-snow me-1", **{"aria-hidden": "true"}), "Climate on"],
                     className="badge rounded-pill bg-info-subtle text-info-emphasis climate-on-badge")


def _climate_stop(car: Car, remote, pending):
    """While the climate runs, its stop under the charge: starting it stays in the Climate sheet."""
    waiting = is_pending(pending, car.vin, "precond", True)
    label = [dbc.Spinner(size="sm", spinner_class_name="me-2"), "Waiting for car…"] if waiting else \
        [html.I(className="bi bi-snow me-2", **{"aria-hidden": "true"}), "Stop climate"]
    # place: the Climate sheet on the same page has its own Start/Stop
    return action_button("precond", car.vin, label, place="home", color="danger",
                         className="big-button w-100 home-action stop climate-stop", disabled=not remote or waiting)


def _facts(car: Car):
    """Two by two: mileage, battery health, next service, climate."""
    unit = units.current()
    tiles = [ui.fact_tile("Mileage", ui.distance(read(lambda: car.status.timed_odometer.mileage), unit))]
    if car.has_battery():
        soh = read(lambda: Database.get_last_soh_by_vin(car.vin))
        if soh:
            tiles.append(ui.fact_tile("Battery health", ui.percent(soh)))
    service = maintenance(car.vin)
    if service:
        days, mileage = service.get("days"), service.get("mileage")
        tiles.append(ui.fact_tile("Service in", [ui.fmt(days), " days"] if isinstance(days, int)
                                  else ui.distance(mileage, unit)))
    # the climate is the row under the tiles; here the air outside as the car measured it
    tiles.append(ui.fact_tile("Outside", _outside_temp(read(lambda: car.status.environment.air.temp))))
    # big screen: the next service in km and the 12 V battery as rows under the tiles
    rows = []
    if service and isinstance(service.get("mileage"), (int, float)):
        rows.append(ui.list_row("Next service", ui.distance(service["mileage"], unit)))
    volts = read(lambda: car.status.battery.voltage)
    if isinstance(volts, (int, float)) and 9 <= volts <= 16:
        rows.append(ui.list_row("12 V battery", f"{volts:.1f} V"))
    return [html.Div(tiles, className="fact-grid"),
            ui.list_group(rows, "fact-rows d-none d-lg-block") if rows else None]


def _outside_temp(temp):
    """The air outside as the car measured it, "–" without it."""
    if not isinstance(temp, (int, float)) or isinstance(temp, bool):
        return "–"
    return [ui.fmt(round(temp)), " °C"]


def sheet_rows(car: Car):
    """The rows that open the Charging and the Climate sheet, with the state of each on the right."""
    precond = status_text.precond_text(read(lambda: car.status.preconditionning.air_conditioning.status))
    ready = precond_programs.next_start(read(lambda: current_programs(car)), datetime.now().astimezone())
    charge = None
    if car.has_battery():
        chc = read(lambda: app().chc.get(car.vin))
        right = "Off"
        if chc is not None:
            stop = chc.get_stop_hour()
            parts = [ui.percent(chc.percentage_threshold)] if chc.percentage_threshold < 100 else []
            if stop and any(stop):
                parts += [" · "] if parts else []
                parts.append(f"{stop[0]:02d}:{stop[1]:02d}")
            right = parts or "Off"
        charge = ui.sheet_link("charge", "Charging", right, "bi-ev-station-fill", "green", glyph=True)
    failure = read(lambda: car.status.preconditionning.air_conditioning.failure_cause)
    if failure:  # the tile with it is gone: the row says it
        precond = status_text.precond_failure_text(failure)
    climate = " · ".join(part for part in (precond, f"{ready:%H:%M}" if ready else None) if part) or None
    return ui.list_group([
        charge,
        ui.sheet_link("climate", "Climate", climate, "bi-snow", "blue", glyph=True),
    ], class_name="sheet-rows")


def _status_link(text="Status"):
    return dcc.Link(text, href=dash_app.get_relative_path(status_data.STATUS_PATH), className="alert-link")


def login_notice():
    """PSA refused the login: nothing new comes before a new one, which only the settings page can start.
    Or its login server is down: that says nothing about the login, and passes on its own."""
    manager = read(lambda: app().myp.manager)
    state = status_data.login_state(manager)
    if state == status_data.LOGIN_SERVER_DOWN:
        return dbc.Alert([html.I(className="bi bi-cloud-slash-fill me-2", **{"aria-hidden": "true"}),
                          html.Strong("PSA can't be reached. "),
                          f"Its login server answers with an error (HTTP {manager.login_server_unavailable()}), so "
                          "the car can't be read for now. This is on the side of PSA, nothing to do here: it's tried "
                          "again on its own. The data below is the last one received. ", _status_link()],
                         color="warning", className="login-notice")
    if state != status_data.LOGIN_REFUSED:
        return None
    return dbc.Alert([html.I(className="bi bi-exclamation-octagon-fill me-2", **{"aria-hidden": "true"}),
                      html.Strong("Login refused by PSA. "),
                      "The car can't be read until you log in again, the data below is the last one received. ",
                      dcc.Link("Log in again", href=dash_app.get_relative_path("/config"), className="alert-link")],
                     color="danger", className="login-notice")


def render_status(car: Car, pending=None):
    notice = login_notice()
    if car.status is None:
        return [notice, dbc.Alert("No status received from the car yet.", color="warning")]
    remote = remote_ready()
    unit = units.current()
    # in the panel: over the stage, the map and its floating title would cover it
    return [*_stage(car, remote, unit),
            html.Div([html.Div(className="panel-grabber", **{"aria-hidden": "true"}), notice, _hero(car),
                      _tiles(car, remote, pending), *_facts(car), sheet_rows(car), report_line(car)],
                     className="car-panel")]


def get_home_layout():
    cars = app().myp.vehicles_list
    if not cars:
        return dbc.Alert("No car found for this account.", color="warning")
    return html.Div([
        car_select(CAR_SELECT),
        dcc.Interval(id=POLL, interval=POLL_MS),
        html.Div(render_status(cars[0]), id=STATUS_DIV, className="home-status"),
    ], className="page")


@dash_app.callback(Output(STATUS_DIV, "children"),
                   Input(POLL, "n_intervals"), Input(CAR_SELECT, "value"), Input(PENDING_STORE, "data"))
def refresh_status(_, vin, pending):
    if not vin:
        raise PreventUpdate
    return render_status(get_car(vin), pending)
