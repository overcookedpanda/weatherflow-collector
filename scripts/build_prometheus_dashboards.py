#!/usr/bin/env python3
"""Build the Prometheus dashboards in grafana/dashboards/prometheus.

Run from the repository root after changing this file:

    python3 scripts/build_prometheus_dashboards.py

The dashboards query the series made by the collector's Prometheus output
(see storage/prometheus_metrics.py). Each dashboard is built twice:

- grafana/dashboards/prometheus/: metric, in the units the Tempest reports
  (Celsius, m/s, mb, mm, km)
- grafana/dashboards/prometheus/imperial/: Fahrenheit, mph, inHg, inches and
  miles, converted in the queries

Import the set you want. The two sets have different UIDs and link only to
dashboards of their own units.
"""

import json
import pathlib

OUT = pathlib.Path(__file__).resolve().parent.parent / "grafana" / "dashboards" / "prometheus"
DS = {"type": "prometheus", "uid": "${datasource}"}
INFRA_DS = {"type": "prometheus", "uid": "${infra_datasource}"}
LOGS_DS = {"type": "loki", "uid": "${logs_datasource}"}
SEL = 'station_name=~"$station_name",collector_type=~"$collector_type"'
STATION = 'station_name=~"$station_name"'

SENSOR_FLAGS = (
    "lightning_failed",
    "lightning_noise",
    "lightning_disturber",
    "pressure_failed",
    "temperature_failed",
    "rh_failed",
    "wind_failed",
    "precip_failed",
    "light_uv_failed",
    "power_booster_detected",
    "power_booster_depleted",
    "power_booster_shore_power",
)


class Units:
    """Unit conversion done in PromQL, so one builder serves both sets."""

    def __init__(self, imperial):
        self.imperial = imperial
        self.name = "imperial" if imperial else "metric"
        self.temp_unit = "fahrenheit" if imperial else "celsius"
        self.speed_unit = "velocitymph" if imperial else "velocityms"
        self.pressure_unit = "pressurehg" if imperial else "pressurembar"
        self.pressure_decimals = 3 if imperial else 1
        self.rain_unit = "lengthin" if imperial else "lengthmm"
        self.rain_decimals = 2 if imperial else 1
        self.distance_unit = "lengthmi" if imperial else "lengthkm"
        self.distance_label = "mi" if imperial else "km"
        self.density_label = "lb/ft³" if imperial else "kg/m³"

    def _scale(self, expr, factor, offset=0):
        if not self.imperial:
            return expr
        return f"(({expr}) * {factor} + {offset})" if offset else f"(({expr}) * {factor})"

    def temp(self, expr):
        return self._scale(expr, 1.8, 32)

    def temp_delta(self, expr):
        return self._scale(expr, 1.8)

    def speed(self, expr):
        return self._scale(expr, 2.236936)

    def pressure(self, expr):
        return self._scale(expr, 0.02953)

    def rain(self, expr):
        return self._scale(expr, 0.0393701)

    def distance(self, expr):
        return self._scale(expr, 0.621371)

    def density(self, expr):
        return self._scale(expr, 0.062428)


# ---- template variables -----------------------------------------------------


def query_variable(name, label, metric, label_name, **extra):
    query = f"label_values({metric}, {label_name})"
    return {
        "name": name,
        "label": label,
        "type": "query",
        "datasource": DS,
        "query": {"query": query, "refId": name},
        "definition": query,
        "refresh": 2,
        "current": {},
        "sort": 1,
        "hide": 0,
        **extra,
    }


def variables(include_collector_type=True, extra=()):
    items = [
        {
            "name": "datasource",
            "label": "Data source",
            "type": "datasource",
            "query": "prometheus",
            "current": {},
            "hide": 0,
        },
        query_variable(
            "station_name",
            "Station",
            # Stations that report only wind or status (during an outage of the
            # other sensors) still need to be selectable.
            '{__name__=~"weatherflow_(obs_air_temperature|rapid_wind_wind_speed|device_status_uptime|hub_status_uptime)"}',
            "station_name",
            includeAll=True,
            multi=True,
        ),
    ]
    if include_collector_type:
        items.append(
            query_variable(
                "collector_type",
                "Source",
                '{__name__=~"weatherflow_(obs_air_temperature|rapid_wind_wind_speed)"}',
                "collector_type",
                description="primary is the source set by WEATHERFLOW_COLLECTOR_PRIMARY_SOURCE.",
                current={"text": "primary", "value": "primary"},
                includeAll=False,
                multi=False,
            )
        )
    items.extend(extra)
    return items


def custom_variable(name, label, values, default, description=""):
    return {
        "name": name,
        "label": label,
        "description": description,
        "type": "custom",
        "query": ",".join(values),
        "current": {"text": default, "value": default},
        "options": [{"text": v, "value": v, "selected": v == default} for v in values],
        "hide": 0,
    }


def textbox_variable(name, label, default, description=""):
    return {
        "name": name,
        "label": label,
        "description": description,
        "type": "textbox",
        "query": default,
        "current": {"text": default, "value": default},
        "hide": 0,
    }


def datasource_variable(name, label, plugin, description=""):
    return {
        "name": name,
        "label": label,
        "description": description,
        "type": "datasource",
        "query": plugin,
        "current": {},
        "hide": 0,
    }


# ---- layout and panels ------------------------------------------------------


class Layout:
    """Places panels on Grafana's 24-column grid, left to right."""

    def __init__(self):
        self.x = self.y = self.row_height = 0
        self.next_id = 1

    def place(self, panel, w, h):
        if self.x + w > 24:
            self.x, self.y = 0, self.y + self.row_height
            self.row_height = 0
        panel["gridPos"] = {"x": self.x, "y": self.y, "w": w, "h": h}
        panel["id"] = self.next_id
        self.next_id += 1
        self.x += w
        self.row_height = max(self.row_height, h)
        return panel

    def row(self, title):
        if self.x:
            self.x, self.y = 0, self.y + self.row_height
            self.row_height = 0
        panel = {"type": "row", "title": title, "collapsed": False, "panels": []}
        return self.place(panel, 24, 1)


def target(expr, legend="", ref="A", instant=False, fmt="time_series", ds=DS):
    return {
        "datasource": ds,
        "expr": expr,
        "legendFormat": legend,
        "refId": ref,
        "instant": instant,
        "range": not instant,
        "format": fmt,
    }


def stat(title, expr, unit, decimals=1, description="", legend="{{station_name}}", ds=DS, no_value=None):
    panel = {
        "type": "stat",
        "title": title,
        "description": description,
        "datasource": ds,
        "targets": [target(expr, legend, instant=True, ds=ds)],
        "fieldConfig": {"defaults": {"unit": unit, "decimals": decimals}, "overrides": []},
        "options": {
            "reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": False},
            "colorMode": "value",
            "graphMode": "none",
            "textMode": "auto",
            "justifyMode": "auto",
            "orientation": "auto",
        },
    }
    if no_value:
        panel["fieldConfig"]["defaults"]["noValue"] = no_value
    return panel


def text_stat(title, expr, description=""):
    """Shows the value label of an info series, such as "Partly Cloudy"."""
    panel = stat(title, f"max by (station_name, value) ({expr})", "none", 0, description,
                 legend="{{station_name}}: {{value}}")
    panel["options"]["textMode"] = "name"
    panel["options"]["colorMode"] = "none"
    return panel


def _station_legend(expr, legend, ds):
    """Prefix the station to fixed legends, so lines stay apart when several are selected."""
    if ds is DS and "station_name" in expr and "{{" not in legend:
        return "{{station_name}} " + legend
    return legend


def timeseries(title, targets, unit, description="", draw="line", stack=False, decimals=None,
               interval=None, ds=DS):
    defaults = {
        "unit": unit,
        "custom": {
            "drawStyle": draw,
            "lineWidth": 1,
            "fillOpacity": 10 if draw == "line" else 80,
            "showPoints": "never",
            "spanNulls": 300000,
            "stacking": {"mode": "normal" if stack else "none"},
        },
    }
    if decimals is not None:
        defaults["decimals"] = decimals
    panel = {
        "type": "timeseries",
        "title": title,
        "description": description,
        "datasource": ds,
        "targets": [
            target(expr, _station_legend(expr, legend, ds), ref=chr(ord("A") + i), ds=ds)
            for i, (expr, legend) in enumerate(targets)
        ],
        "fieldConfig": {"defaults": defaults, "overrides": []},
        "options": {
            "legend": {"displayMode": "list", "placement": "bottom", "showLegend": True},
            "tooltip": {"mode": "multi", "sort": "none"},
        },
    }
    if interval:
        panel["interval"] = interval
    return panel


def heatmap(title, expr, description="", interval="5m"):
    """Bucket counts over time, from a histogram's increase per interval."""
    tgt = target(expr, "{{le}}", fmt="heatmap")
    return {
        "type": "heatmap",
        "title": title,
        "description": description,
        "datasource": DS,
        "interval": interval,
        "targets": [tgt],
        "fieldConfig": {"defaults": {}, "overrides": []},
        "options": {
            "calculate": False,
            "cellGap": 1,
            "color": {"mode": "scheme", "scheme": "Oranges", "exponent": 0.5, "steps": 64, "fill": "dark-orange"},
            "filterValues": {"le": 1e-9},
            "rowsFrame": {"layout": "auto"},
            "yAxis": {"axisPlacement": "left", "unit": "lengthkm", "reverse": False},
            "tooltip": {"mode": "single", "yHistogram": True, "showColorScale": False},
            "legend": {"show": True},
            "cellValues": {"unit": "short"},
        },
    }


def flag_table(title, description=""):
    """The device's sensor_status bits, one row per flag, without alarm colors."""
    names = "|".join(SENSOR_FLAGS)
    expr = (
        "max by (station_name, device_name, serial_number, flag) (label_replace("
        f'{{__name__=~"weatherflow_device_status_sensor_({names})",{STATION}}}, '
        '"flag", "$1", "__name__", "weatherflow_device_status_sensor_(.+)"))'
    )
    return {
        "type": "table",
        "title": title,
        "description": description,
        "datasource": DS,
        "targets": [target(expr, ref="A", instant=True, fmt="table")],
        "transformations": [
            {
                "id": "organize",
                "options": {
                    "excludeByName": {"Time": True},
                    "renameByName": {
                        "station_name": "Station",
                        "device_name": "Device",
                        "serial_number": "Serial",
                        "flag": "Flag",
                        "Value": "Reported",
                    },
                },
            }
        ],
        "fieldConfig": {
            "defaults": {
                "mappings": [
                    {"type": "value", "options": {"0": {"text": "clear"}, "1": {"text": "set"}}}
                ]
            },
            "overrides": [],
        },
        "options": {"showHeader": True, "cellHeight": "sm"},
    }


def logs(title, expr, description=""):
    return {
        "type": "logs",
        "title": title,
        "description": description,
        "datasource": LOGS_DS,
        "targets": [{"datasource": LOGS_DS, "expr": expr, "refId": "A", "queryType": "range"}],
        "options": {
            "showTime": True,
            "wrapLogMessage": True,
            "sortOrder": "Descending",
            "enableLogDetails": True,
            "dedupStrategy": "none",
        },
    }


def log_volume(title, expr, description=""):
    panel = timeseries(title, [(expr, "{{level}}")], "short", description, draw="bars", stack=True)
    panel["datasource"] = LOGS_DS
    for tgt in panel["targets"]:
        tgt["datasource"] = LOGS_DS
        tgt.pop("format", None)
        tgt.pop("instant", None)
        tgt["queryType"] = "range"
    return panel


def forecast_table(title, columns, key, description=""):
    """An instant table merging one query per column, joined on key.

    Each query is aggregated to the same labels (station and horizon) so the
    rows share every field but the value, which the merge needs; the raw
    series would differ on __name__ and never merge.
    """
    targets = [
        target(f"max by (station_name, {key}) ({expr})", ref=chr(ord("A") + i), instant=True, fmt="table")
        for i, (expr, _name, _unit) in enumerate(columns)
    ]
    renames = {f"Value #{chr(ord('A') + i)}": name for i, (_e, name, _u) in enumerate(columns)}
    overrides = [
        {"matcher": {"id": "byName", "options": name}, "properties": [{"id": "unit", "value": unit}]}
        for _e, name, unit in columns
    ]
    return {
        "type": "table",
        "title": title,
        "description": description,
        "datasource": DS,
        "targets": targets,
        "transformations": [
            {"id": "merge", "options": {}},
            {
                "id": "organize",
                "options": {
                    "excludeByName": {"Time": True},
                    "renameByName": {**renames, key: "Ahead"},
                    "indexByName": {key: 0},
                },
            },
            {
                "id": "convertFieldType",
                "options": {"conversions": [{"targetField": "Ahead", "destinationType": "number"}]},
            },
            {"id": "sortBy", "options": {"sort": [{"field": "Ahead", "desc": False}]}},
        ],
        "fieldConfig": {"defaults": {"decimals": 1}, "overrides": overrides},
        "options": {"showHeader": True, "cellHeight": "sm"},
    }


def dashboard(u, uid, title, description, panels, tags, include_collector_type=True,
              time_from="now-24h", extra_variables=()):
    suffix = ", imperial" if u.imperial else ""
    return {
        "uid": f"{uid}-imperial" if u.imperial else uid,
        "title": f"WeatherFlow - {title} (Prometheus{suffix})",
        "description": description,
        "tags": ["weatherflow", "prometheus", u.name, *tags],
        "editable": True,
        "graphTooltip": 1,
        "refresh": "1m",
        "schemaVersion": 39,
        "time": {"from": time_from, "to": "now"},
        "timezone": "browser",
        "templating": {"list": variables(include_collector_type, extra_variables)},
        "annotations": {"list": []},
        "links": [
            {
                "type": "dashboards",
                "tags": ["weatherflow", "prometheus", u.name],
                "asDropdown": True,
                "title": "WeatherFlow",
                "includeVars": True,
                "keepTime": True,
            }
        ],
        "panels": panels,
    }


# ---- shared expressions -----------------------------------------------------


def _per_module(metric, job='job!=""'):
    """Per-minute increase of a module counter, summed over its metrics.

    Scraped series carry job and instance, so several collectors stay apart.
    Remote write sends the same counters without a job label; those count only
    for a module and metric no scraped series covers, so a backend fed both
    ways does not add the two copies together.
    """
    # job!="" keeps the remote-written copy out even when $job is All (.*).
    matchers = job if job == 'job!=""' else f'{job},job!=""'
    scraped = f"increase({metric}{{{matchers}}}[5m])"
    remote = f'increase({metric}{{job=""}}[5m])'
    return f"sum by (module_name) ({scraped} or on (module_name, metric_name) {remote}) / 5"


def obs(field):
    return f"weatherflow_obs_{field}{{{SEL}}}"


def by_station(expr):
    return f"max by (station_name) ({expr})"


def _minute_deltas(metric):
    """Per-minute growth of a counter, against its last value in the hour before.

    Summed over a range these add up to the counter's growth, so no change is
    lost between adjacent intervals as with increase() per interval. The
    previous value is the last one seen in the preceding hour, so a scrape
    gap of up to an hour does not make a held total look new. When there is
    no usable earlier value (a new series, such as the first strike, or a
    collector restart that reset it), the whole value counts only if the
    counter was created within the hour.
    """
    previous = f"last_over_time({metric}[1h] offset 1m)"
    # Counting the whole value needs evidence the counter is new: its
    # <name>_created time is within the hour. A counter back after a longer
    # collection gap has an old creation time and counts nothing for that gap.
    created = f"last_over_time({_created_selector(metric)}[1h])"
    new = f"({metric} * 1 and ignoring (le) ({created} > time() - 3600))"
    return f"(({metric} - {previous}) >= 0 or {new})"


def _created_selector(metric):
    """The <name>_created series that goes with a counter selector."""
    name, brace, labels = metric.partition("{")
    for suffix in ("_total", "_bucket", "_sum", "_count"):
        if name.endswith(suffix):
            name = name[: -len(suffix)]
            break
    return f"{name}_created{brace}{labels}"


def counted(metric, window, by="station_name"):
    """How much a counter grew over window (a duration or $__interval/$__range)."""
    return f"sum by ({by}) (sum_over_time(({_minute_deltas(metric)})[{window}:1m]))"


# The station's local midnight, as of the query's end. The forecast collector
# refreshes it every forecast fetch (60 seconds by default), so for at most one
# fetch interval after midnight it still names yesterday's.
MIDNIGHT = f"max by (station_name) (weatherflow_forecast_current_day_start_local{{{STATION}}} @ end())"


def counted_since_midnight(metric):
    """How much a counter grew since the station's local midnight.

    Instant panels only: the cutoff is the midnight before the query's end.
    Each step holds the minute before it, so the step at midnight (holding
    23:59 to 00:00) is left out.
    The window covers a 25-hour daylight-saving day; the midnight comes from
    the forecast collector's day_start_local.
    """
    return (
        f"sum by (station_name) (sum_over_time((({_minute_deltas(metric)}) "
        f"and on (station_name) ({MIDNIGHT} < time()))[26h:1m]))"
    )


RAIN_TOTAL = f"weatherflow_obs_rain_accumulated_total{{{SEL}}}"
# The daily gauge where the source reports one (REST, websocket); otherwise the
# running total since local midnight (UDP observations carry no daily gauge).
RAIN_TODAY = (
    f"(max by (station_name) (weatherflow_obs_local_daily_rain_accumulation{{{SEL}}} "
    f"or weatherflow_obs_local_day_rain_accumulation{{{SEL}}}) "
    f"or {counted_since_midnight(RAIN_TOTAL)})"
)
STRIKE_HEATMAP = counted(f"weatherflow_evt_strike_distance_km_bucket{{{SEL}}}", "$__interval", by="le")


def rapid_wind_avg(window):
    """Mean of every rapid wind reading over window, whatever the scrape interval."""
    return (
        f"{counted(f'weatherflow_rapid_wind_wind_speed_samples_sum{{{SEL}}}', window)} / "
        f"{counted(f'weatherflow_rapid_wind_wind_speed_samples_count{{{SEL}}}', window)}"
    )


def rain_over(window):
    return counted(RAIN_TOTAL, window)


def strikes_over(window):
    return counted(f"weatherflow_evt_strike_events_total{{{SEL}}}", window)


def current_info(field):
    """Text from the current-conditions series, the one carrying station_id.

    Today's daily forecast and the first hourly forecast share the measurement
    with other labels; without the filter they would show beside it.
    """
    return f'weatherflow_forecast_current_{field}_info{{{STATION},station_id!=""}}'


# ---- dashboards -------------------------------------------------------------


def current_conditions(u):
    layout = Layout()
    panels = [
        layout.row("Now"),
        layout.place(stat("Temperature", u.temp(obs("air_temperature")), u.temp_unit), 4, 4),
        layout.place(stat("Dew point", u.temp(obs("calculated_dew_point")), u.temp_unit), 4, 4),
        layout.place(stat("Humidity", obs("relative_humidity"), "percent", 0), 4, 4),
        layout.place(
            stat("Sea level pressure", u.pressure(obs("calculated_sea_level_pressure")), u.pressure_unit,
                 u.pressure_decimals),
            4,
            4,
        ),
        layout.place(stat("Wind", u.speed(f"weatherflow_rapid_wind_wind_speed{{{SEL}}}"), u.speed_unit), 4, 4),
        layout.place(stat("Wind direction", f"weatherflow_rapid_wind_wind_direction{{{SEL}}}", "degree", 0), 4, 4),
        layout.place(stat("Wind gust", u.speed(obs("wind_gust")), u.speed_unit), 4, 4),
        layout.place(stat("UV index", obs("uv"), "none"), 4, 4),
        layout.place(stat("Solar radiation", obs("solar_radiation"), "Wm2", 0), 4, 4),
        layout.place(stat("Rain today", u.rain(RAIN_TODAY), u.rain_unit, u.rain_decimals), 4, 4),
        layout.place(
            stat(
                "Lightning strikes, last hour",
                counted(f"weatherflow_obs_lightning_strike_count_total{{{SEL}}}", "1h"),
                "none",
                0,
            ),
            4,
            4,
        ),
        layout.place(stat("Battery", obs("battery"), "volt", 2), 4, 4),
        layout.row("Trends"),
        layout.place(
            timeseries(
                "Temperature",
                [(u.temp(obs("air_temperature")), "Temperature"), (u.temp(obs("calculated_dew_point")), "Dew point")],
                u.temp_unit,
            ),
            12,
            8,
        ),
        layout.place(timeseries("Humidity", [(obs("relative_humidity"), "Humidity")], "percent"), 12, 8),
        layout.place(
            timeseries(
                "Wind",
                [
                    (u.speed(obs("wind_lull")), "Lull"),
                    (u.speed(obs("wind_avg")), "Average"),
                    (u.speed(obs("wind_gust")), "Gust"),
                    (u.speed(f"weatherflow_rapid_wind_wind_speed{{{SEL}}}"), "Rapid"),
                ],
                u.speed_unit,
            ),
            12,
            8,
        ),
        layout.place(
            timeseries(
                "Pressure",
                [
                    (u.pressure(obs("calculated_sea_level_pressure")), "Sea level"),
                    (u.pressure(obs("station_pressure")), "Station"),
                ],
                u.pressure_unit,
                decimals=u.pressure_decimals,
            ),
            12,
            8,
        ),
        layout.place(timeseries("Rain per interval", [(u.rain(rain_over("$__interval")), "{{station_name}}")],
                                u.rain_unit, draw="bars", decimals=u.rain_decimals, interval="1h"), 12, 8),
        layout.place(
            timeseries(
                "Lightning",
                [
                    (obs("lightning_strike_count"), "Strikes"),
                    (u.distance(obs("lightning_strike_avg_distance")), f"Average distance ({u.distance_label})"),
                ],
                "none",
                draw="bars",
            ),
            12,
            8,
        ),
        layout.place(
            timeseries(
                "Sun",
                [(obs("solar_radiation"), "Solar radiation (W/m²)"), (obs("uv"), "UV index")],
                "none",
            ),
            12,
            8,
        ),
        layout.place(timeseries("Brightness", [(obs("illuminance"), "Illuminance")], "lux"), 12, 8),
    ]
    return dashboard(
        u,
        "weatherflow-prom-current",
        "Current Conditions",
        "Live readings from the collector's Prometheus output.",
        panels,
        ["current"],
    )


def forecast(u):
    layout = Layout()
    daily = lambda field: f"weatherflow_forecast_daily_{field}{{{STATION}}}"  # noqa: E731
    hourly = lambda field, extra="": f"weatherflow_forecast_hourly_{field}{{{STATION}{extra}}}"  # noqa: E731
    panels = [
        layout.row("Today"),
        layout.place(
            stat("High", u.temp(f'weatherflow_forecast_daily_air_temp_high{{{STATION},days_ahead="0"}}'), u.temp_unit),
            6,
            4,
        ),
        layout.place(
            stat("Low", u.temp(f'weatherflow_forecast_daily_air_temp_low{{{STATION},days_ahead="0"}}'), u.temp_unit),
            6,
            4,
        ),
        layout.place(
            stat("Chance of rain", f'weatherflow_forecast_daily_precip_probability{{{STATION},days_ahead="0"}}', "percent", 0),
            6,
            4,
        ),
        layout.place(
            stat("Next hour", u.temp(hourly("air_temperature", ',hours_ahead="1"')), u.temp_unit),
            6,
            4,
        ),
        layout.row("Days ahead"),
        layout.place(
            forecast_table(
                "Daily forecast",
                [
                    (u.temp(daily("air_temp_high")), "High", u.temp_unit),
                    (u.temp(daily("air_temp_low")), "Low", u.temp_unit),
                    (daily("precip_probability"), "Chance of rain", "percent"),
                ],
                "days_ahead",
                "Ahead is days from today; 0 is today.",
            ),
            24,
            10,
        ),
        layout.row("Hours ahead"),
        layout.place(
            forecast_table(
                "Hourly forecast",
                [
                    (u.temp(hourly("air_temperature")), "Temperature", u.temp_unit),
                    (hourly("relative_humidity"), "Humidity", "percent"),
                    (hourly("precip_probability"), "Chance of rain", "percent"),
                    (u.speed(hourly("wind_avg")), "Wind", u.speed_unit),
                    (u.pressure(hourly("sea_level_pressure")), "Pressure", u.pressure_unit),
                ],
                "hours_ahead",
                "Ahead is hours from now.",
            ),
            24,
            12,
        ),
        layout.row("Forecast vs observed"),
        layout.place(
            timeseries(
                "Temperature: forecast an hour earlier vs observed",
                [
                    (u.temp(obs("air_temperature")), "Observed"),
                    (
                        u.temp(hourly("air_temperature", ',hours_ahead="1"') + " offset 1h"),
                        "Forecast 1h ahead",
                    ),
                ],
                u.temp_unit,
                "Compares each hour's observation with the forecast made an hour before.",
            ),
            24,
            9,
        ),
    ]
    return dashboard(
        u,
        "weatherflow-prom-forecast",
        "Forecast",
        "Tempest forecasts from the collector's Prometheus output.",
        panels,
        ["forecast"],
    )


def collector_health(u):
    layout = Layout()
    panels = [
        layout.row("Freshness"),
        layout.place(
            stat(
                "Seconds since last observation",
                f"(time() - max by (station_name) (max_over_time(weatherflow_obs_observed_timestamp_seconds{{{SEL}}}[24h]))) < 86400",
                "s",
                0,
                "Age of the station's latest reading in the last 24 hours, which keeps "
                "growing if the station stops reporting even while Prometheus keeps scraping.",
                no_value="No reading in 24h",
            ),
            8,
            4,
        ),
        layout.place(
            stat(
                "Seconds since last rapid wind",
                f"(time() - max by (station_name) (max_over_time(weatherflow_rapid_wind_observed_timestamp_seconds{{{SEL}}}[24h]))) < 86400",
                "s",
                0,
                no_value="No reading in 24h",
            ),
            8,
            4,
        ),
        layout.place(
            stat("Station battery", f"weatherflow_obs_battery{{{SEL}}}", "volt", 2),
            8,
            4,
        ),
        layout.row("Collector"),
        layout.place(
            timeseries(
                "Events per minute by module",
                [(_per_module("weatherflow_system_metrics_rate"), "{{module_name}}")],
                "none",
            ),
            12,
            8,
        ),
        layout.place(
            timeseries(
                "Errors per minute by module",
                [(_per_module("weatherflow_system_metrics_errors"), "{{module_name}}")],
                "none",
            ),
            12,
            8,
        ),
        layout.place(
            timeseries(
                "Processing time by metric",
                [("max by (metric_name) (weatherflow_system_metrics_duration)", "{{metric_name}}")],
                "s",
            ),
            24,
            8,
        ),
    ]
    return dashboard(
        u,
        "weatherflow-prom-health",
        "Collector Health",
        "Is data arriving, and how the collector is doing.",
        panels,
        ["health"],
    )


def overview(u):
    layout = Layout()
    temp = obs("air_temperature")
    panels = [
        layout.row("Today"),
        layout.place(stat("Current", u.temp(by_station(temp)), u.temp_unit), 4, 5),
        layout.place(
            stat("Observed high", u.temp(by_station(f"max_over_time({temp}[$__range])")), u.temp_unit,
                 description="Highest reading in the dashboard's time range (today by default)."),
            4,
            5,
        ),
        layout.place(
            stat("Observed low", u.temp(f"min by (station_name) (min_over_time({temp}[$__range]))"), u.temp_unit,
                 description="Lowest reading in the dashboard's time range (today by default)."),
            4,
            5,
        ),
        layout.place(
            stat("Forecast high", u.temp(f'weatherflow_forecast_daily_air_temp_high{{{STATION},days_ahead="0"}}'),
                 u.temp_unit),
            4,
            5,
        ),
        layout.place(
            stat("Forecast low", u.temp(f'weatherflow_forecast_daily_air_temp_low{{{STATION},days_ahead="0"}}'),
                 u.temp_unit),
            4,
            5,
        ),
        layout.place(text_stat("Sky", current_info("conditions")), 4, 5),
        layout.place(stat("Humidity", by_station(obs("relative_humidity")), "percent", 0), 4, 4),
        layout.place(
            stat("Pressure", u.pressure(by_station(obs("calculated_sea_level_pressure"))), u.pressure_unit,
                 u.pressure_decimals),
            4,
            4,
        ),
        layout.place(text_stat("Pressure trend", current_info("pressure_trend")), 4, 4),
        layout.place(stat("Wind", u.speed(rapid_wind_avg("5m")), u.speed_unit,
                          description="Average of every rapid wind reading over the last 5 completed minutes."), 4, 4),
        layout.place(stat("Wind direction", by_station(f"weatherflow_rapid_wind_wind_direction{{{SEL}}}"),
                          "degree", 0), 4, 4),
        layout.place(
            stat("Chance of rain", f'weatherflow_forecast_daily_precip_probability{{{STATION},days_ahead="0"}}',
                 "percent", 0),
            4,
            4,
        ),
        layout.place(stat("Rain today", u.rain(RAIN_TODAY), u.rain_unit, u.rain_decimals), 4, 4),
        layout.place(stat("Lightning strikes", strikes_over("$__range"), "none", 0,
                          "Strikes in the dashboard's time range."), 4, 4),
        layout.place(stat("UV index", by_station(obs("uv")), "none"), 4, 4),
        layout.place(
            stat("Sunrise", "max by (station_name) (weatherflow_forecast_current_sunrise{%s}) * 1000" % STATION,
                 "dateTimeAsLocalNoDateIfToday", 0),
            4,
            4,
        ),
        layout.place(
            stat("Sunset", "max by (station_name) (weatherflow_forecast_current_sunset{%s}) * 1000" % STATION,
                 "dateTimeAsLocalNoDateIfToday", 0),
            4,
            4,
        ),
        layout.place(stat("Battery", by_station(obs("battery")), "volt", 2), 4, 4),
    ]
    return dashboard(
        u,
        "weatherflow-prom-overview",
        "Overview",
        "Today at a glance. Observed high, low and lightning cover the dashboard's time "
        "range (from your browser's midnight by default); rain and the forecast use the "
        "station's local day.",
        panels,
        ["overview"],
        time_from="now/d",
    )


def rain_and_lightning(u):
    layout = Layout()
    strike_avg = (
        f"{counted(f'weatherflow_evt_strike_distance_km_sum{{{SEL}}}', '$__range')} / "
        f"{counted(f'weatherflow_evt_strike_distance_km_count{{{SEL}}}', '$__range')}"
    )
    panels = [
        layout.row("Rain"),
        layout.place(stat("Accumulation", u.rain(rain_over("$__range")), u.rain_unit, u.rain_decimals,
                          "Rain in the dashboard's time range."), 6, 4),
        layout.place(stat("Rain today", u.rain(RAIN_TODAY), u.rain_unit, u.rain_decimals), 6, 4),
        layout.place(
            stat("Duration today", by_station(obs("precip_minutes_local_day")), "m", 0,
                 "Minutes of rain since local midnight."),
            6,
            4,
        ),
        layout.place(stat("Rain starts", counted(f"weatherflow_evt_precip_events_total{{{SEL}}}", "$__range"),
                          "none", 0, "Rain-start events in the dashboard's time range."), 6, 4),
        layout.place(
            timeseries("Precipitation amounts", [(u.rain(rain_over("$__interval")), "Rain")], u.rain_unit,
                       "Rain per interval.", draw="bars", decimals=u.rain_decimals, interval="10m"),
            24,
            8,
        ),
        layout.row("Lightning"),
        layout.place(stat("Strikes", strikes_over("$__range"), "none", 0,
                          "Strikes in the dashboard's time range."), 6, 4),
        layout.place(
            stat("Last strike", f"max by (station_name) (weatherflow_evt_strike_observed_timestamp_seconds{{{SEL}}}) * 1000",
                 "dateTimeFromNow", 0, "Time of the latest strike, while the collector still holds it."),
            6,
            4,
        ),
        layout.place(stat("Last strike distance", u.distance(by_station(f"weatherflow_evt_strike_distance{{{SEL}}}")),
                          u.distance_unit, 0), 6, 4),
        layout.place(stat("Average distance", u.distance(strike_avg), u.distance_unit, 1,
                          "Mean strike distance in the dashboard's time range."), 6, 4),
        layout.place(
            heatmap("Strikes / Distance", STRIKE_HEATMAP,
                    "Strike count per reported distance (km) and interval."),
            24,
            10,
        ),
        layout.place(
            timeseries("Strikes per interval", [(strikes_over("$__interval"), "Strikes")], "none",
                       draw="bars", decimals=0, interval="5m"),
            24,
            7,
        ),
    ]
    return dashboard(
        u,
        "weatherflow-prom-rain-lightning",
        "Rain and Lightning",
        "Rain amounts and lightning strikes, including the strike-distance heat map.",
        panels,
        ["rain", "lightning"],
        time_from="now-7d",
    )


def today_so_far(u):
    layout = Layout()
    panels = [
        layout.row("Today so far"),
        layout.place(text_stat("Sky", current_info("conditions")), 6, 4),
        layout.place(text_stat("Pressure trend", current_info("pressure_trend")), 6, 4),
        layout.place(stat("Wind direction (rapid)", by_station(f"weatherflow_rapid_wind_wind_direction{{{SEL}}}"),
                          "degree", 0), 6, 4),
        layout.place(stat("Rain today", u.rain(RAIN_TODAY), u.rain_unit, u.rain_decimals), 6, 4),
        layout.place(
            timeseries(
                "Temperature",
                [
                    (u.temp(obs("air_temperature")), "Air"),
                    (u.temp(obs("feels_like")), "Feels like"),
                    (u.temp(obs("calculated_dew_point")), "Dew point"),
                    (u.temp(obs("wet_bulb_temperature")), "Wet bulb"),
                ],
                u.temp_unit,
            ),
            12,
            8,
        ),
        layout.place(timeseries("Relative humidity", [(obs("relative_humidity"), "Humidity")], "percent"), 12, 8),
        layout.place(
            timeseries("Station pressure", [(u.pressure(obs("station_pressure")), "Station")], u.pressure_unit,
                       decimals=u.pressure_decimals),
            12,
            8,
        ),
        layout.place(
            timeseries(f"Air density ({u.density_label})", [(u.density(obs("air_density")), "Air density")], "none",
                       decimals=4),
            12,
            8,
        ),
        layout.place(
            timeseries("Solar radiation / UV", [(obs("solar_radiation"), "Solar radiation (W/m²)"), (obs("uv"), "UV index")],
                       "none"),
            12,
            8,
        ),
        layout.place(timeseries("Illuminance", [(obs("illuminance"), "Illuminance")], "lux"), 12, 8),
        layout.place(
            timeseries(
                "Wind speed (rapid average)",
                [
                    (u.speed(rapid_wind_avg("$__interval")), "Rapid, interval average"),
                    (u.speed(obs("wind_gust")), "Gust"),
                    (u.speed(obs("wind_lull")), "Lull"),
                ],
                u.speed_unit,
                "The rapid line averages every reading (about one per 3 seconds) in each interval, "
                "not only scraped ones.",
                interval="2m",
            ),
            24,
            8,
        ),
        layout.place(timeseries("Rain per interval", [(u.rain(rain_over("$__interval")), "{{station_name}}")],
                                u.rain_unit, draw="bars", decimals=u.rain_decimals, interval="10m"), 12, 8),
        layout.place(heatmap("Lightning strikes / distance", STRIKE_HEATMAP), 12, 8),
    ]
    return dashboard(
        u,
        "weatherflow-prom-today",
        "Today So Far",
        "Everything since midnight. Charts start at your browser's midnight; Rain today "
        "uses the station's local midnight.",
        panels,
        ["today"],
        time_from="now/d",
    )


def device_details(u):
    layout = Layout()
    dev = lambda field: f"weatherflow_device_status_{field}{{{STATION}}}"  # noqa: E731
    hub = lambda field: f"weatherflow_hub_status_{field}{{{STATION}}}"  # noqa: E731
    by_device = lambda expr: f"max by (station_name, device_name, serial_number) ({expr})"  # noqa: E731
    sensors_ok = stat("Sensors OK", f'min by (station_name) ({dev("sensors_ok")})', "none", 0,
                      "1 when no device at the station reports a sensor flag (sensor_status bits 0-8). "
                      "Some firmware versions set these bits while every reading is normal, "
                      "so check the readings before treating a flag as a failure.")
    sensors_ok["options"]["colorMode"] = "none"
    sensors_ok["fieldConfig"]["defaults"]["mappings"] = [
        {"type": "value", "options": {"1": {"text": "No flags"}, "0": {"text": "Flags reported"}}}
    ]
    panels = [
        layout.row("Station"),
        layout.place(sensors_ok, 6, 4),
        layout.place(stat("sensor_status", by_device(dev("sensor_status")), "none", 0,
                          "Raw bitmask from each device's device_status message.",
                          legend="{{station_name}} {{device_name}}"), 6, 4),
        layout.place(stat("Uptime", by_device(dev("uptime")), "s", 0, legend="{{station_name}} {{device_name}}"), 6, 4),
        layout.place(stat("Firmware", by_device(dev("firmware_revision")), "none", 0, legend="{{station_name}} {{device_name}}"), 6, 4),
        layout.place(
            timeseries("Battery voltage", [(by_device(dev("voltage")), "{{station_name}} {{device_name}}")], "volt", decimals=2),
            12,
            8,
        ),
        layout.place(
            timeseries(
                "RSSI",
                [(by_device(dev("rssi")), "{{station_name}} {{device_name}}"), (by_device(dev("hub_rssi")), "{{station_name}} hub, seen by {{device_name}}")],
                "dBm",
                decimals=0,
            ),
            12,
            8,
        ),
        layout.place(
            flag_table("Station-reported flags",
                       "The device_status sensor_status bits as the station reports them. "
                       "Names follow WeatherFlow's UDP API; see the Sensors OK note."),
            12,
            10,
        ),
        layout.row("Hub"),
        layout.place(stat("Hub uptime", by_station(hub("uptime")), "s", 0), 6, 4),
        layout.place(stat("Hub firmware", by_station(hub("firmware_revision")), "none", 0), 6, 4),
        layout.place(stat("Hub reboots", by_station(hub("radio_stats_reboot_count")), "none", 0), 6, 4),
        layout.place(stat("Hub RSSI", by_station(hub("rssi")), "dBm", 0), 6, 4),
    ]
    return dashboard(
        u,
        "weatherflow-prom-device",
        "Device Details",
        "Station and hub health: battery, signal, uptime, firmware and reported flags.",
        panels,
        ["device"],
        include_collector_type=False,
        time_from="now-7d",
    )


def historical(u):
    layout = Layout()
    temp = obs("air_temperature")
    def agg(fn, expr):
        # A low must stay the lowest across a station's series (a replaced
        # device adds one), so reduce lows with min and the rest with max.
        if fn == "avg":
            return (
                f"sum by (station_name) (sum_over_time({expr}[$__interval])) / "
                f"sum by (station_name) (count_over_time({expr}[$__interval]))"
            )
        reducer = "min" if fn == "min" else "max"
        return f"{reducer} by (station_name) ({fn}_over_time({expr}[$__interval]))"
    panels = [
        layout.row("Daily"),
        layout.place(
            timeseries(
                "High / low per interval",
                [(u.temp(agg("max", temp)), "High"), (u.temp(agg("min", temp)), "Low")],
                u.temp_unit,
                draw="bars",
                interval="1d",
            ),
            12,
            8,
        ),
        layout.place(
            timeseries("Rain per interval", [(u.rain(rain_over("$__interval")), "Rain")], u.rain_unit, draw="bars",
                       decimals=u.rain_decimals, interval="1d"),
            12,
            8,
        ),
        layout.row("Temperature"),
        layout.place(
            timeseries(
                "Air temperature",
                [(u.temp(agg("max", temp)), "High"), (u.temp(agg("avg", temp)), "Average"), (u.temp(agg("min", temp)), "Low")],
                u.temp_unit,
                interval="1h",
            ),
            24,
            8,
        ),
        layout.place(timeseries("Feels like", [(u.temp(agg("avg", obs("feels_like"))), "Feels like")], u.temp_unit,
                                interval="1h"), 12, 7),
        layout.place(timeseries("Dew point", [(u.temp(agg("avg", obs("calculated_dew_point"))), "Dew point")],
                                u.temp_unit, interval="1h"), 12, 7),
        layout.place(timeseries("Heat index", [(u.temp(agg("max", obs("calculated_heat_index"))), "Heat index")],
                                u.temp_unit, interval="1h"), 12, 7),
        layout.place(timeseries("Wind chill", [(u.temp(agg("min", obs("calculated_wind_chill"))), "Wind chill")],
                                u.temp_unit, interval="1h"), 12, 7),
        layout.row("Air"),
        layout.place(timeseries("Humidity", [(agg("avg", obs("relative_humidity")), "Humidity")], "percent",
                                interval="1h"), 12, 7),
        layout.place(
            timeseries("Station pressure", [(u.pressure(agg("avg", obs("station_pressure"))), "Station")],
                       u.pressure_unit, decimals=u.pressure_decimals, interval="1h"),
            12,
            7,
        ),
        layout.place(
            timeseries(f"Air density ({u.density_label})", [(u.density(agg("avg", obs("air_density"))), "Air density")],
                       "none", decimals=4, interval="1h"),
            12,
            7,
        ),
        layout.place(
            timeseries(
                "Wind",
                [(u.speed(agg("avg", obs("wind_avg"))), "Average"), (u.speed(agg("max", obs("wind_gust"))), "Gust")],
                u.speed_unit,
                interval="1h",
            ),
            12,
            7,
        ),
        layout.row("Sun"),
        layout.place(
            timeseries(
                "Solar radiation / UV",
                [(agg("avg", obs("solar_radiation")), "Solar radiation (W/m²)"), (agg("max", obs("uv")), "UV index")],
                "none",
                interval="1h",
            ),
            12,
            7,
        ),
        layout.place(timeseries("Illuminance", [(agg("avg", obs("illuminance")), "Illuminance")], "lux",
                                interval="1h"), 12, 7),
    ]
    return dashboard(
        u,
        "weatherflow-prom-historical",
        "Historical",
        "Longer-term trends, aggregated per interval. AMP holds data from when "
        "the Prometheus output was turned on; older history stays in InfluxDB.",
        panels,
        ["historical"],
        time_from="now-30d",
    )


def forecast_vs_observed(u):
    layout = Layout()

    def fc(field):
        return f'weatherflow_forecast_hourly_{field}{{{STATION},hours_ahead="$hours_ahead"}} offset ${{hours_ahead}}h'

    def pair(title, obs_expr, fc_expr, unit, convert=lambda e: e, decimals=None):
        return timeseries(
            title,
            [(convert(by_station(obs_expr)), "Observed"), (convert(by_station(fc(fc_expr))), "Forecast")],
            unit,
            "Each observation against the forecast made $hours_ahead hours before it. Forecasts "
            "are matched by their lead time rounded to the hour, so a pairing can be up to "
            "30 minutes off.",
            decimals=decimals,
        )

    panels = [
        layout.row("Forecast made $hours_ahead hours earlier vs observed"),
        layout.place(pair("Temperature", obs("air_temperature"), "air_temperature", u.temp_unit, u.temp), 12, 8),
        layout.place(pair("Humidity", obs("relative_humidity"), "relative_humidity", "percent"), 12, 8),
        layout.place(
            pair("Pressure", obs("calculated_sea_level_pressure"), "sea_level_pressure", u.pressure_unit,
                 u.pressure, u.pressure_decimals),
            12,
            8,
        ),
        layout.place(pair("Wind", obs("wind_avg"), "wind_avg", u.speed_unit, u.speed), 12, 8),
        layout.place(pair("UV", obs("uv"), "uv", "none"), 12, 8),
        layout.place(
            timeseries(
                "Precipitation",
                [
                    (
                        u.rain(
                            rain_over("1h")
                        ),
                        "Observed, last hour",
                    ),
                    (u.rain(by_station(fc("precip"))), "Forecast"),
                ],
                u.rain_unit,
                "Observed rain per hour against the forecast amount made $hours_ahead hours before.",
                decimals=u.rain_decimals,
            ),
            12,
            8,
        ),
    ]
    hours = custom_variable(
        "hours_ahead",
        "Hours ahead",
        ["1", "3", "6", "12", "24"],
        "1",
        "How far ahead the compared forecast was made.",
    )
    return dashboard(
        u,
        "weatherflow-prom-fvo",
        "Forecast vs Observed",
        "How well the forecast matched what the station measured.",
        panels,
        ["forecast"],
        time_from="now-2d",
        extra_variables=[hours],
    )


def system_stats(u):
    layout = Layout()
    proc = 'job=~"$job"'
    # Remote write sends the module series without a job label.
    modules = 'job=~"($job)|"'
    # cAdvisor names Docker containers in `name`; Alloy's Docker log source in `container`.
    container = 'name="$container"'
    log_stream = '$log_label="$container"'
    panels = [
        layout.row("Collector process"),
        layout.place(stat("Uptime", f"time() - max(process_start_time_seconds{{{proc}}})", "s", 0,
                          "Since the collector process started."), 6, 4),
        layout.place(
            stat(
                "Starts",
                f"sum(changes(process_start_time_seconds{{{proc}}}[$__range])) + "
                f"(count(min_over_time(process_start_time_seconds{{{proc}}}[$__range]) > time() - $__range_s) "
                "or vector(0))",
                "none",
                0,
                "Process starts inside the dashboard's time range: restarts seen, plus a "
                "first start if the process began within the range.",
            ),
            6,
            4,
        ),
        layout.place(stat("Memory", f"max(process_resident_memory_bytes{{{proc}}})", "bytes", 0), 6, 4),
        layout.place(stat("CPU", f"rate(process_cpu_seconds_total{{{proc}}}[5m])", "percentunit", 1), 6, 4),
        layout.row("Collector modules"),
        layout.place(
            timeseries("Processing time by metric",
                       [(f"max by (metric_name) (weatherflow_system_metrics_duration{{{modules}}})", "{{metric_name}}")], "s"),
            12,
            8,
        ),
        layout.place(
            timeseries("Errors per minute by module",
                       [(_per_module("weatherflow_system_metrics_errors", proc), "{{module_name}}")],
                       "none"),
            12,
            8,
        ),
        layout.row("Container"),
        layout.place(
            timeseries("Container CPU", [(f"sum(rate(container_cpu_usage_seconds_total{{{container}}}[5m]))", "CPU")],
                       "percentunit", ds=INFRA_DS,
                       description="cAdvisor metrics, for example from Grafana Alloy."),
            8,
            7,
        ),
        layout.place(
            timeseries("Container memory", [(f"sum(container_memory_working_set_bytes{{{container}}})", "Working set")],
                       "bytes", ds=INFRA_DS),
            8,
            7,
        ),
        layout.place(
            timeseries(
                "Container network",
                [
                    (f"sum(rate(container_network_receive_bytes_total{{{container}}}[5m]))", "Received"),
                    (f"sum(rate(container_network_transmit_bytes_total{{{container}}}[5m]))", "Sent"),
                ],
                "Bps",
                ds=INFRA_DS,
            ),
            8,
            7,
        ),
        layout.row("Logs"),
        layout.place(
            log_volume(
                "Log lines by level",
                # The level may be wrapped in ANSI color codes, so match the bare word.
                f'sum by (level) (count_over_time({{{log_stream}}} | regexp "(?P<level>DEBUG|INFO|WARNING|ERROR|CRITICAL)" [$__interval]))',
            ),
            24,
            6,
        ),
        layout.place(logs("Collector logs", f"{{{log_stream}}}"), 24, 12),
    ]
    extra = [
        datasource_variable("infra_datasource", "Host metrics", "prometheus",
                            "Prometheus with cAdvisor container metrics (for example Grafana Cloud via Alloy)."),
        datasource_variable("logs_datasource", "Logs", "loki", "Loki with the collector container's logs."),
        query_variable(
            "job",
            "Scrape job",
            "process_start_time_seconds",
            "job",
            description="Job label your Prometheus or Alloy scrape gives the collector's endpoint. "
            "Module panels also show series without a job label, as remote write sends them.",
            includeAll=True,
            allValue=".*",
            current={"text": "weatherflow-collector", "value": "weatherflow-collector"},
        ),
        textbox_variable("container", "Container", "weatherflow-collector",
                         "Container name, as in cAdvisor's name label and your Loki stream label."),
        custom_variable("log_label", "Log label", ["container", "service_name"], "container",
                        "Loki stream label holding the container name: container (for example from "
                        "a discovery.relabel rule) or service_name (Grafana's Docker example)."),
    ]
    return dashboard(
        u,
        "weatherflow-prom-system",
        "System Stats",
        "The collector process, its container and its logs.",
        panels,
        ["system"],
        include_collector_type=False,
        time_from="now-24h",
        extra_variables=extra,
    )


DASHBOARDS = (
    ("weatherflow-overview", overview),
    ("weatherflow-current_conditions", current_conditions),
    ("weatherflow-today_so_far", today_so_far),
    ("weatherflow-rain_and_lightning", rain_and_lightning),
    ("weatherflow-forecast", forecast),
    ("weatherflow-forecast_vs_observed", forecast_vs_observed),
    ("weatherflow-historical", historical),
    ("weatherflow-device_details", device_details),
    ("weatherflow-collector_health", collector_health),
    ("weatherflow-system_stats", system_stats),
)


def outputs():
    """(path, dashboard) for every dashboard in both unit sets."""
    for imperial in (False, True):
        units = Units(imperial)
        folder = OUT / "imperial" if imperial else OUT
        for name, build in DASHBOARDS:
            yield folder / f"{name}.json", build(units)


def main():
    for path, board in outputs():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(board, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        print(f"wrote {path.relative_to(OUT.parent.parent.parent)}")


if __name__ == "__main__":
    main()
