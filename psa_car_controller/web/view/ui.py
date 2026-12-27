"""Small building blocks shared by the mobile pages."""
import math

import dash_bootstrap_components as dbc
import plotly.graph_objects as go
from dash import dcc, html
from dash.dependencies import Output

from psa_car_controller.web import units
from psa_car_controller.web.view import status_text

TOAST = "app-toast"
TOAST_OUTPUTS = ("children", "header", "icon", "is_open")


def toast():
    """One toast in the app shell; pages send messages to it with toast_outputs() + toast_message()."""
    return dbc.Toast(id=TOAST, is_open=False, duration=4000, dismissable=True, className="app-toast")


def toast_outputs():
    return [Output(TOAST, prop, allow_duplicate=True) for prop in TOAST_OUTPUTS]


def toast_message(message, ok=True):
    return message, "Sent" if ok else "Error", "success" if ok else "danger", True


def local_time(date, text, time_format="datetime"):
    """A date shown in the time zone of the browser: clientside.js replaces text, written in the one of the server."""
    return html.Time(text, dateTime=date.isoformat(), className="local-time", **{"data-format": time_format})


def local_datetime(date):
    return local_time(date, f"{date.astimezone():%a %d %b, %H:%M}")


def page_title(title, subtitle=None):
    return html.Div([html.H1(title, className="h4 mb-0"),
                     html.Small(subtitle, className="text-body-secondary") if subtitle else None],
                    className="page-title")


def section(title, children, extra=None, class_name=None):
    return html.Section([html.Div([html.H2(title, className="section-title"), extra],
                                  className="d-flex align-items-center justify-content-between"),
                         *children], className=f"page-section {class_name}" if class_name else "page-section")


def columns(left, right, class_name=None):
    """Two columns on a big screen, one after the other below (10_mobile.css): the reading and tab order stay the same
    on all widths, left comes first."""
    return html.Div([html.Div(left, className="page-col"), html.Div(right, className="page-col")],
                    className=f"page-columns {class_name}" if class_name else "page-columns")


def stat_tile(label, value, unit="", icon=None):
    return html.Div([
        html.Div([html.I(className=f"bi {icon} me-1") if icon else None, label], className="stat-label"),
        html.Div([html.Span(value, className="stat-value"), html.Span(unit, className="stat-unit")]),
    ], className="stat-tile")


def stat_grid(tiles):
    return html.Div(tiles, className="stat-grid")


def info_row(icon, label, value, href=None):
    content = [html.I(className=f"bi {icon} me-3"),
               html.Span(label, className="flex-grow-1"),
               html.Span(value, className="text-body-secondary info-value")]
    if href:
        return html.A(content, href=href, target="_blank", rel="noopener",
                      className="list-group-item list-group-item-action d-flex align-items-center text-body")
    return html.Div(content, className="list-group-item d-flex align-items-center")


# the cable and the charge as a badge in the title row: (text, icon, colour)
CHARGE_BADGES = {
    "Charging": ("Charging", "bi-lightning-charge-fill", "success"),
    "Charged": ("Charged", "bi-battery-full", "success"),
    "Charging failed": ("Charging failed", "bi-exclamation-triangle-fill", "danger"),
    "Plugged in, not charging": ("Plugged in", "bi-plug-fill", "primary"),
    "Unplugged": ("Unplugged", "bi-plug", "secondary"),
}


def charge_badge(state):
    """A badge for the first part of status_text.charging_text, None for an unknown state."""
    badge = CHARGE_BADGES.get(state)
    if badge is None:
        return None
    text, icon, color = badge
    return html.Span([html.I(className=f"bi {icon} me-1"), text],
                     className=f"badge rounded-pill charge-badge bg-{color}-subtle text-{color}-emphasis")


def _known(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def fmt(value, digits=0):
    """A number in the language of the browser, clientside.js replaces text; "–" when unknown."""
    if not _known(value):
        return "–"
    return html.Data(f"{value:,.{digits}f}".replace(",", " "), value=str(value), className="local-number",
                     **{"data-digits": digits})


def percent(value, digits=0):
    """A percentage as the language of the browser writes it ("80%", "80 %", "%80"), clientside.js replaces text;
    "–" when unknown."""
    if not _known(value):
        return "–"
    return html.Data(f"{value:.{digits}f} %", value=str(value), className="local-number",
                     **{"data-digits": digits, "data-style": "percent"})


def with_unit(value, unit, digits=0):
    """fmt with a unit, "–" alone when unknown. Children of a component, not text."""
    number = fmt(value, digits)
    return [number, f" {unit}"] if number != "–" else number


def number_label(template, *values):
    """The props of an aria-label with whole numbers, a {} each: it can't hold fmt, so clientside.js writes it again
    from data-label, where {12345} is a number. "–" when unknown."""
    return {"aria-label": template.format(*[status_text.format_int(value) for value in values]),
            "data-label": template.format(*[f"{{{round(value)}}}" if _known(value) else "–" for value in values])}


def distance(km, unit):
    """A distance stored in km as a whole number in the display unit."""
    return with_unit(units.distance(km, unit), units.distance_label(unit))


def next_service(maintenance, unit=units.KM):
    """Distance and days left until the next service, e.g. "12 000 km · 150 days"; None when unknown.
    Both can be negative once the service is overdue. Children of a component, not text."""
    if not maintenance:
        return None
    mileage, days = maintenance.get("mileage"), maintenance.get("days")
    parts = []
    if _known(mileage):
        parts.append((distance(abs(mileage), unit), mileage))
    if _known(days):
        parts.append((with_unit(abs(days), "day" if abs(days) == 1 else "days"), days))
    children = []
    for number, value in parts:
        if children:
            children.append(" · ")
        children.extend(number)
        if value < 0:
            children.append(" overdue")
    return children or None


def power(kw):
    return ["≈", fmt(kw, 1), " kW"]


def flag(name):
    """A command line flag, on one line: browsers break after the hyphens of "--offline"."""
    return html.Code(name, className="text-nowrap")


def period_chips(chip_id, periods, value, scroll=False):
    """Segmented control to pick a time range; periods is {value: label}. scroll: for many segments, as wide as their
    text and scrolled sideways when they don't fit."""
    return dbc.RadioItems(id=chip_id, value=value, inline=True, persistence=True, persistence_type="local",
                          options=[{"label": label, "value": key} for key, label in periods.items()],
                          className="segmented segmented-scroll" if scroll else "segmented", inputClassName="btn-check",
                          labelClassName="segment", labelCheckedClassName="active")


def link_row(icon, label, href):
    """List row that opens another page, with the chevron phones use for "goes somewhere"."""
    return dcc.Link([html.I(className=f"bi {icon} me-3"),
                     html.Span(label, className="flex-grow-1"),
                     html.I(className="bi bi-chevron-right text-body-secondary")],
                    href=href, className="list-group-item list-group-item-action d-flex align-items-center text-body")


def bar_chart(chart_id, x, y, unit, color="#0d6efd", height=200):
    # pylint: disable=too-many-arguments,too-many-positional-arguments
    """Small bar chart sized for phones: no toolbar, no zoom, values on hover.
    Text colors come from the CSS (.mini-chart) so the chart follows the light/dark theme."""
    fig = go.Figure(go.Bar(x=x, y=y, marker_color=color, hovertemplate=f"%{{x}}<br>%{{y:.1f}} {unit}<extra></extra>"))
    fig.update_layout(height=height, margin={"l": 8, "r": 8, "t": 8, "b": 8}, showlegend=False,
                      paper_bgcolor="rgba(0,0,0,0)", plot_bgcolor="rgba(0,0,0,0)", bargap=0.25,
                      xaxis={"fixedrange": True, "showgrid": False, "linecolor": "rgba(128,128,128,0.3)"},
                      yaxis={"fixedrange": True, "ticksuffix": f" {unit}", "gridcolor": "rgba(128,128,128,0.2)"},
                      font={"size": 11})
    return dcc.Graph(id=chart_id, figure=fig, config={"displayModeBar": False, "responsive": True},
                     className="mini-chart")


# Building blocks of the new UI: grouped lists with an icon tile, a count badge, the battery bar with
# its labelled limit and the row of the times that belong to a charge. Colors and sizes live in 10_mobile.css.

# colour names of the icon tiles; white symbols on them stay at 3:1 or more in both themes (10_mobile.css)
TILE_COLORS = ("blue", "green", "orange", "indigo", "teal", "gray", "red")


def icon_tile(icon, color="blue"):
    """A small rounded square with a white symbol, the leading part of a list_row. Decoration: hidden from readers."""
    if color not in TILE_COLORS:
        color = "gray"
    return html.Span(html.I(className=f"bi {icon}"), className=f"icon-tile tile-{color}", **{"aria-hidden": "true"})


LIST_ROW_CLASS = "list-group-item list-row d-flex align-items-center"


def list_row(label, right=None, icon=None, color="blue", sub=None, href=None, row_id=None, external=False):
    # pylint: disable=too-many-arguments,too-many-positional-arguments
    """One row of a grouped list: optional icon tile, the label (with a second line), what sits on the right.
    href makes the whole row a link with the chevron phones use for "goes somewhere"."""
    text = html.Span(label, className="list-row-label") if sub is None else html.Span(
        [html.Span(label, className="list-row-label d-block"), html.Small(sub, className="list-row-sub d-block")],
        className="d-block")
    children = [icon_tile(icon, color) if icon else None, html.Span(text, className="flex-grow-1 min-w-0"),
                html.Span(right, className="list-row-value") if right is not None else None]
    class_name = LIST_ROW_CLASS
    extra = {"id": row_id} if row_id else {}
    if href:
        children.append(html.I(className="bi bi-chevron-right list-row-chevron", **{"aria-hidden": "true"}))
        if external:
            return html.A(children, href=href, target="_blank", rel="noopener",
                          className=class_name + " list-group-item-action text-body", **extra)
        return dcc.Link(children, href=href, className=class_name + " list-group-item-action text-body", **extra)
    return html.Div(children, className=class_name, **extra)


STATUS_ICON = {"ok": "bi-check-circle-fill", "warn": "bi-pause-circle-fill", "error": "bi-exclamation-circle-fill",
               "off": "bi-dash-circle", "unknown": "bi-question-circle"}


def status_badge(value, level):
    """A state as a pill: its symbol and its text say it, the colour only repeats them. level: "ok" (green), "warn"
    (orange, a passing problem that heals itself), "error" (red), "off" (grey) or "unknown" (grey, not known yet)."""
    level = level if level in STATUS_ICON else "unknown"
    return html.Span([html.I(className=f"bi {STATUS_ICON[level]} me-1", **{"aria-hidden": "true"}), value],
                     className=f"badge rounded-pill status-badge status-{level}")


def list_group(rows, class_name=None):
    """Rows on one card with hairline separators (the grouped look of the settings)."""
    return html.Div([row for row in rows if row is not None],
                    className="list-group list-grouped" + (f" {class_name}" if class_name else ""))


def badge_count(count, label):
    """A small round count, e.g. open problems; None for 0. label is read by screen readers ("1 problem")."""
    if not isinstance(count, int) or count <= 0:
        return None
    return html.Span(str(count) if count < 100 else "99+", className="badge-count", title=label,
                     role="status", **{"aria-label": label})


def _clamp_percent(value):
    return max(0.0, min(100.0, float(value))) if _known(value) else None


def battery_bar(level, limit=None, charging=False, name="Battery", estimate=None, start=None, notes=None):
    # pylint: disable=too-many-arguments,too-many-positional-arguments,too-many-locals
    """The battery (or tank) as a bar: the level filled, the limit of the automatic stop as a mark with its label
    above ("Limit 80 %"), the part still to charge striped while charging. Not by colour alone: the limit has its
    words, the whole bar its aria-label, in the numbers of the browser (number_label).
    start: the level the charge started at, a thin mark on the bar. notes: words under the bar, [(position in
    percent or "end", children)], e.g. the time left to the stop under the limit."""
    value = _clamp_percent(level)
    stop = _clamp_percent(limit) if _known(limit) and 0 < limit < 100 else None
    style = {"--level": f"{value or 0:g}%"}
    template, values = f"{name} {{}} percent", [value]
    if value is None:
        template, values = f"{name} level unknown", []
    parts = [html.Div(className="battery-bar-fill")]
    # the level the charge is estimated at now, past the reported one: lighter, and in words next to the level
    guess = _clamp_percent(estimate) if _known(estimate) else None
    if guess is not None and value is not None and guess > value:
        style["--estimate"] = f"{guess:g}%"
        template += ", estimated {} percent now"
        values.append(round(guess))
        parts.append(html.Div(className="battery-bar-estimate"))
    begin = _clamp_percent(start) if _known(start) else None
    if begin is not None and value is not None and begin < value:
        style["--start"] = f"{begin:g}%"
        template += ", charging since {} percent"
        values.append(round(begin))
        parts.append(html.Div(className="battery-bar-start"))
    if charging and value is not None:
        # one light sweeping over what this charge added, the estimate included: from the start to the end
        style["--sweep-from"] = f"{begin if begin is not None and begin < value else 0:g}%"
        style["--sweep-to"] = style.get("--estimate", f"{value:g}%")
        parts.append(html.Div(className="battery-bar-sweep"))
    if stop is not None:
        style["--limit"] = f"{stop:g}%"
        template += ", charging to the {} percent limit" if charging else ", limit {} percent"
        values.append(stop)
        if charging and value is not None and value < stop:
            parts.append(html.Div(className="battery-bar-target"))
        parts.append(html.Div(className="battery-bar-mark"))
    return html.Div([
        html.Div(["Limit ", percent(stop)], className="battery-bar-label", **{"aria-hidden": "true"})
        if stop is not None else None,
        html.Div(parts, className="battery-bar-track"),
        html.Div([html.Span(children, className="battery-bar-note" + (" at-end" if at == "end" else ""),
                            style=None if at == "end" else {"--at": f"{_clamp_percent(at):g}%"})
                  for at, children in notes], className="battery-bar-notes") if notes else None,
    ], className="battery-bar" + (" with-limit" if stop is not None else "") + (" charging" if charging else ""),
        style=style, role="img", **number_label(template, *values))


def time_row(parts):
    """The times that belong to a charge in one quiet row, each with its symbol: [(icon, children), ...].
    Parts that are None are left out; None when nothing is left."""
    items = [html.Span([html.I(className=f"bi {icon} me-1", **{"aria-hidden": "true"}) if icon else None,
                        *(children if isinstance(children, list) else [children])], className="time-row-item")
             for icon, children in (part for part in parts if part and part[1])]
    return html.Div(items, className="time-row") if items else None


def _with_badge(label, badge):
    """The label of the level row with the words of the cable badge: inside role="img" it isn't read itself."""
    words = getattr(badge, "children", None)
    words = words[-1] if isinstance(words, list) and words and isinstance(words[-1], str) else None
    return {key: f"{value}, {words}" for key, value in label.items()} if words else label


def level_block(level, range_km, unit=units.KM, limit=None, charging=False, name="Battery", times=None,
                estimate=None, start=None, notes=None, reported=None, badge=None):
    # pylint: disable=too-many-arguments,too-many-positional-arguments,too-many-locals
    """The level big, the range next to it, the bar with the limit below and the row of the times under it.
    estimate: the level PSACC reckons the charge is at now (ChargeControl.forecast). While there is one it is the
    big number ("≈ 60 %", green as the bar), the level the car reported goes small under it with its age
    (reported: "13 min ago"). badge: the state of the cable, left of the range."""
    shown = _known(estimate) and _known(level) and round(estimate) > round(level)
    if shown:
        big = html.Span(["≈\u2009", percent(min(estimate, 100))], className="level-value charging estimated",
                        title="Estimated from how fast the charge goes, until the car reports again")
        # the seal says "from the car" without words; readers get them
        small = html.Span([html.I(className="bi bi-patch-check-fill me-1", **{"aria-hidden": "true"}),
                           html.Span("Reported by the car: ", className="visually-hidden"),
                           percent(level), *([" · ", reported] if reported else [])],
                          className="level-reported", title="Reported by the car")
        label = number_label(f"{name} about {{}} percent now, the car reported {{}} percent, range {{}} "
                             f"{units.distance_label(unit)}", min(estimate, 100), level,
                             units.distance(range_km, unit))
    else:
        # charging: green as the bar, also right after the car reported (no estimate above it yet)
        big, small = html.Span(percent(level), className="level-value" + (" charging" if charging else "")), None
        label = number_label(f"{name} {{}} percent, range {{}} {units.distance_label(unit)}", level,
                             units.distance(range_km, unit))
    return html.Div([
        # the reported level under the estimate it comes from, the range on the right
        html.Div([html.Div([big, small], className="level-main"),
                  html.Div([badge, html.Span(distance(range_km, unit), className="level-range")],
                           className="level-side")], className="level-row",
                 role="img", **_with_badge(label, badge)),
        battery_bar(level, limit, charging, name, estimate if shown else None, start, notes),
        times,
    ], className="level-block")


SHEETS = ("charge", "climate")


def sheet(name, title, children, icon=None):
    """A sheet over the page on phones, a column of the page on a big screen (10_mobile.css). Open while the address
    ends in #<name> (or the page was reached at /<name>), see openSheets in clientside.js: the back button and Esc
    close it, the focus goes to its title and back to what opened it."""
    title_id = f"sheet-{name}-title"
    return html.Div([
        html.A(className="sheet-backdrop", href="#car", tabIndex="-1", **{"aria-hidden": "true"}),
        html.Section([
            html.Div([
                html.H2([html.I(className=f"bi {icon} me-2", **{"aria-hidden": "true"}) if icon else None, title],
                        id=title_id, tabIndex="-1", className="sheet-title"),
                html.A(html.I(className="bi bi-x-lg", **{"aria-hidden": "true"}), href="#car",
                       className="sheet-close", title="Close", **{"aria-label": f"Close {title}"}),
            ], className="sheet-head"),
            html.Div(children, className="sheet-body"),
        ], className="sheet-panel", role="dialog", **{"aria-labelledby": title_id, "aria-modal": "true"}),
    ], id=f"sheet-{name}", className="sheet", **{"data-sheet": name})


def sheet_link(name, label, right=None, icon=None, color="blue", sub=None, glyph=False):
    # pylint: disable=too-many-arguments,too-many-positional-arguments
    """The row that opens a sheet: a link to its hash, so it works without the script and with the back button.
    glyph: the symbol in its colour without a tile (the rows of the Car page)."""
    if glyph and icon:
        label, icon = [html.I(className=f"bi {icon} row-glyph glyph-{color}", **{"aria-hidden": "true"}), label], None
    row = list_row(label, right, icon, color, sub)
    return html.A([*row.children, html.I(className="bi bi-chevron-right list-row-chevron", **{"aria-hidden": "true"})],
                  href=f"#{name}", className=f"{LIST_ROW_CLASS} list-group-item-action text-body",
                  **{"aria-haspopup": "dialog", "aria-controls": f"sheet-{name}"})


def back_link(label, href):
    """Back to the page a sub-page belongs to (Settings > Activity), 44 px high."""
    return dcc.Link([html.I(className="bi bi-chevron-left me-1", **{"aria-hidden": "true"}), label], href=href,
                    className="back-link")


def fact_tile(label, value):
    """A fact of the car as a small card: the label quiet above, the value big."""
    return html.Div([html.Div(label, className="fact-label"), html.Div(value, className="fact-value")],
                    className="fact-tile")
