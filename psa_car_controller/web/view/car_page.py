"""The Car page: the car with its map, Charge and Climate as sheets over it (columns on a big screen).

/charge and /climate are the same page with that sheet open (openSheets in clientside.js), so old bookmarks and
links keep working. The pages of charge.py and climate.py keep their callbacks: their hidden car pickers follow the
one of this page."""
import dash_bootstrap_components as dbc
from dash import html
from dash.dependencies import Input, Output

from psa_car_controller.web.app import dash_app
from psa_car_controller.web.view import activity, charge, climate, home, ui
from psa_car_controller.web.view.car_access import app

PATHS = ("/", "/charge", "/climate")


def get_car_layout():
    cars = app().myp.vehicles_list
    if not cars:
        return dbc.Alert("No car found for this account.", color="warning")
    page = home.get_home_layout()
    return html.Div([
        *page.children,
        ui.sheet("charge", "Charging", charge.charge_panel(), "bi-ev-station"),
        ui.sheet("climate", "Climate", climate.climate_panel(), "bi-snow"),
        activity.car_column(),
    ], className="page car-page")


# the pickers of the sheets follow the one of the page, the callbacks of charge.py and climate.py stay as they are
dash_app.clientside_callback("function (vin) { return [vin, vin] }",
                             Output(charge.CAR_SELECT, "value"), Output(climate.CAR_SELECT, "value"),
                             Input(home.CAR_SELECT, "value"))
