"""Tests for the series that bring the Prometheus dashboards level with the
InfluxDB ones: strike-distance histogram, event totals, rapid wind summary,
sensor flags, info series and process metrics."""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from storage.prometheus_metrics import (  # noqa: E402
    HISTOGRAM_FIELDS,
    MetricStore,
    SENSOR_STATUS_FLAGS,
    process_exposition,
)

NOW = 1_700_000_000.0
TAGS = {"collector_type": "collector_udp", "station_name": "Test Station", "device_id": "1"}


class Clock:
    def __init__(self, now=NOW):
        self.now = now

    def __call__(self):
        return self.now


def make_store(**kwargs):
    return MetricStore(clock=kwargs.pop("clock", Clock()), **kwargs)


def values(store, name):
    """{labels_dict_as_frozenset: value} for one series name."""
    return {
        frozenset(labels): value
        for (n, labels), (value, _o, _u) in store._latest.items()
        if n == name
    }


def one(store, name):
    found = values(store, name)
    assert len(found) == 1, (name, found)
    return next(iter(found.values()))


def bucket(store, le):
    for labels, value in values(store, "weatherflow_evt_strike_distance_km_bucket").items():
        if ("le", le) in labels:
            return value
    raise AssertionError(f"no bucket le={le}")


def strike(store, ts, distance, energy=100):
    store.add_point(
        "weatherflow_evt_strike", TAGS, {"timestamp": ts, "distance": distance, "energy": energy}, ts
    )


def test_strike_distance_histogram_is_cumulative_and_counts_each_strike_once():
    store = make_store()
    strike(store, NOW - 30, 12)
    strike(store, NOW - 30, 12)  # repeat of the same event: not counted again
    strike(store, NOW - 20, 5)
    strike(store, NOW - 10, 40)

    _name, bounds = HISTOGRAM_FIELDS["weatherflow_evt_strike"]["distance"]
    assert len(values(store, "weatherflow_evt_strike_distance_km_bucket")) == len(bounds) + 1
    assert bucket(store, "1.0") == 0.0
    assert bucket(store, "5.0") == 1.0
    assert bucket(store, "12.0") == 2.0
    assert bucket(store, "37.0") == 2.0
    assert bucket(store, "40.0") == 3.0
    assert bucket(store, "+Inf") == 3.0
    assert one(store, "weatherflow_evt_strike_distance_km_count") == 3.0
    assert one(store, "weatherflow_evt_strike_distance_km_sum") == 57.0
    assert one(store, "weatherflow_evt_strike_events_total") == 3.0


def test_histogram_exposition_declares_one_histogram_family():
    store = make_store()
    strike(store, NOW - 5, 8)
    text = store.exposition()
    assert text.count("# TYPE weatherflow_evt_strike_distance_km histogram") == 1
    assert "weatherflow_evt_strike_distance_km_bucket{" in text
    assert 'le="+Inf"' in text
    assert "# TYPE weatherflow_evt_strike_distance_km_count" not in text
    assert "# TYPE weatherflow_evt_strike_events_total counter" in text


def test_rain_start_events_are_counted():
    store = make_store()
    for ts in (NOW - 300, NOW - 300, NOW - 100):
        store.add_point("weatherflow_evt_precip", TAGS, {"timestamp": ts}, ts)
    assert one(store, "weatherflow_evt_precip_events_total") == 2.0


def test_rapid_wind_summary_averages_every_reading():
    store = make_store()
    for offset, speed in ((9, 2.0), (6, 4.0), (6, 4.0), (3, 6.0)):
        store.add_point("weatherflow_rapid_wind", TAGS, {"wind_speed": speed, "wind_direction": 180}, NOW - offset)
    assert one(store, "weatherflow_rapid_wind_wind_speed_samples_sum") == 12.0
    assert one(store, "weatherflow_rapid_wind_wind_speed_samples_count") == 3.0
    assert one(store, "weatherflow_rapid_wind_wind_speed") == 6.0  # the gauge stays
    assert "# TYPE weatherflow_rapid_wind_wind_speed_samples summary" in store.exposition()


def test_sensor_status_is_split_into_flags():
    store = make_store()
    status = SENSOR_STATUS_FLAGS["lightning_noise"] | SENSOR_STATUS_FLAGS["power_booster_shore_power"]
    store.add_point("weatherflow_device_status", TAGS, {"sensor_status": status}, NOW)
    assert one(store, "weatherflow_device_status_sensor_lightning_noise") == 1.0
    assert one(store, "weatherflow_device_status_sensor_power_booster_shore_power") == 1.0
    assert one(store, "weatherflow_device_status_sensor_wind_failed") == 0.0
    assert one(store, "weatherflow_device_status_sensors_ok") == 0.0

    store.add_point(
        "weatherflow_device_status",
        TAGS,
        {"sensor_status": SENSOR_STATUS_FLAGS["power_booster_shore_power"]},
        NOW + 60,
    )
    # Power bits are not sensor failures.
    assert one(store, "weatherflow_device_status_sensors_ok") == 1.0
    assert one(store, "weatherflow_device_status_sensor_lightning_noise") == 0.0


def test_text_fields_become_a_single_current_info_series():
    store = make_store()
    tags = {"collector_type": "collector_forecast", "station_name": "Test Station"}
    store.add_point("weatherflow_forecast_current", tags, {"conditions": "Clear", "air_temperature": 20}, NOW)
    store.add_point("weatherflow_forecast_current", tags, {"conditions": "Rain Likely"}, NOW + 60)

    info = values(store, "weatherflow_forecast_current_conditions_info")
    assert len(info) == 1
    (labels, value), = info.items()
    assert ("value", "Rain Likely") in labels and value == 1.0

    # Text fields outside the allowlist stay dropped.
    store.add_point("weatherflow_forecast_current", tags, {"serial_number": "XX-1"}, NOW + 120)
    assert not values(store, "weatherflow_forecast_current_serial_number_info")


def test_older_text_value_does_not_replace_newer():
    store = make_store()
    tags = {"collector_type": "collector_udp", "station_name": "Test Station"}
    store.add_point("weatherflow_obs", tags, {"pressure_trend": "rising"}, NOW)
    store.add_point("weatherflow_obs", tags, {"pressure_trend": "falling"}, NOW - 60)
    (labels, _value), = values(store, "weatherflow_obs_pressure_trend_info").items()
    assert ("value", "rising") in labels


def test_process_exposition():
    text = process_exposition()
    assert "# TYPE process_start_time_seconds gauge" in text
    assert "# TYPE process_cpu_seconds_total counter" in text
    assert text.endswith("\n")


def test_rain_total_grows_once_per_reading():
    store = make_store()
    for ts, mm in ((NOW - 180, 0.2), (NOW - 180, 0.2), (NOW - 120, 0.5), (NOW - 60, 0.0)):
        store.add_point("weatherflow_obs", TAGS, {"rain_accumulated": mm}, ts)
    assert one(store, "weatherflow_obs_rain_accumulated_total") == 0.7


def test_future_dated_strike_replay_is_counted_once():
    clock = Clock()
    store = make_store(clock=clock)
    future = NOW + 600  # beyond the tolerance, so the clock's time is used
    strike(store, future, 12)
    clock.now += 1
    strike(store, future, 12)  # the same event again, with a new corrected time
    assert one(store, "weatherflow_evt_strike_events_total") == 1.0
    assert one(store, "weatherflow_evt_strike_distance_km_count") == 1.0
    assert bucket(store, "12.0") == 1.0


def test_future_dated_rapid_wind_replay_is_summed_once():
    clock = Clock()
    store = make_store(clock=clock)
    future = NOW + 600
    store.add_point("weatherflow_rapid_wind", TAGS, {"wind_speed": 3.0}, future)
    clock.now += 1
    store.add_point("weatherflow_rapid_wind", TAGS, {"wind_speed": 3.0}, future)
    assert one(store, "weatherflow_rapid_wind_wind_speed_samples_count") == 1.0
    assert one(store, "weatherflow_rapid_wind_wind_speed_samples_sum") == 3.0


def test_histogram_buckets_are_exposed_in_increasing_order():
    store = make_store()
    strike(store, NOW - 5, 8)
    bounds = [
        line.split('le="')[1].split('"')[0]
        for line in store.exposition().splitlines()
        if line.startswith("weatherflow_evt_strike_distance_km_bucket{")
    ]
    numeric = [float("inf") if b == "+Inf" else float(b) for b in bounds]
    assert numeric == sorted(numeric)
    assert bounds[-1] == "+Inf"


def test_replaced_info_series_gets_a_staleness_marker_for_remote_write():
    import math
    import struct

    from utils.remote_write import encode_write_request

    from storage.prometheus_metrics import STALE_NAN

    store = make_store(queue_samples=True)
    tags = {"collector_type": "collector_forecast", "station_name": "Test Station"}
    store.add_point("weatherflow_forecast_current", tags, {"conditions": "Clear"}, NOW)
    store.drain()
    store.clock.now += 60
    store.add_point("weatherflow_forecast_current", tags, {"conditions": "Rain Likely"}, NOW + 60)

    sent = {labels["value"]: samples for labels, samples in store.drain()}
    (stale_value, stale_ts), = sent["Clear"]
    assert math.isnan(stale_value)
    assert stale_ts > int(NOW * 1000)
    assert sent["Rain Likely"] == [(1.0, int((NOW + 60) * 1000))]
    # The exact staleness bit pattern reaches the wire.
    body = encode_write_request([({"__name__": "x"}, [(STALE_NAN, stale_ts)])])
    assert struct.pack("<Q", 0x7FF0000000000002) in body
    # Scrape output only has the current value.
    assert 'value="Clear"' not in store.exposition()


def _info_samples(store):
    return {labels["value"]: samples for labels, samples in store.drain()}


def test_info_value_that_comes_back_follows_its_staleness_marker():
    import math

    store = make_store(queue_samples=True)
    tags = {"collector_type": "collector_forecast", "station_name": "Test Station"}
    for text in ("Clear", "Rain Likely", "Clear"):  # all at the same instant
        store.add_point("weatherflow_forecast_current", tags, {"conditions": text}, NOW)

    clear = _info_samples(store)["Clear"]
    timestamps = [ts for _v, ts in clear]
    assert timestamps == sorted(timestamps) and len(set(timestamps)) == len(timestamps)
    assert any(math.isnan(v) for v, _ts in clear)
    assert clear[-1][0] == 1.0  # the latest sample is live, not stale
    assert 'value="Clear"' in store.exposition()


def test_info_value_that_comes_back_after_its_marker_was_sent():
    import math

    store = make_store(queue_samples=True)
    tags = {"collector_type": "collector_forecast", "station_name": "Test Station"}
    store.add_point("weatherflow_forecast_current", tags, {"conditions": "Clear"}, NOW)
    store.add_point("weatherflow_forecast_current", tags, {"conditions": "Rain Likely"}, NOW)
    (stale_value, stale_ts), = [s for s in _info_samples(store)["Clear"] if math.isnan(s[0])]

    store.add_point("weatherflow_forecast_current", tags, {"conditions": "Clear"}, NOW)
    (value, ts), = _info_samples(store)["Clear"]
    assert value == 1.0 and ts > stale_ts


def test_remote_write_resends_counters_on_every_push():
    clock = Clock()
    store = make_store(clock=clock, queue_samples=True)
    strike(store, NOW - 5, 8)
    store.add_point("weatherflow_obs", TAGS, {"air_temperature": 20.0}, NOW - 5)
    store.drain()

    clock.now += 30  # no new readings
    sent = {labels["__name__"] for labels, _samples in store.drain()}
    assert "weatherflow_evt_strike_events_total" in sent
    assert "weatherflow_evt_strike_distance_km_bucket" in sent
    assert "weatherflow_obs_air_temperature" not in sent  # gauges are not resent
    assert store.drain() == []  # nothing new within the same millisecond


def test_idle_counters_are_kept_so_a_later_event_still_counts():
    clock = Clock()
    store = make_store(clock=clock, stale_after=900)
    strike(store, NOW, 8)
    clock.now += 20 * 60  # longer than stale_after, no events in between
    store.prune()
    assert one(store, "weatherflow_evt_strike_events_total") == 1.0  # not dropped
    assert not values(store, "weatherflow_evt_strike_distance")  # gauges still expire
    strike(store, clock.now, 8)
    assert one(store, "weatherflow_evt_strike_events_total") == 2.0  # keeps counting
    assert bucket(store, "8.0") == 2.0


def test_resend_follows_an_event_dropped_as_out_of_order():
    clock = Clock()
    store = make_store(clock=clock, queue_samples=True, max_sample_age=600)
    strike(store, NOW - 5, 8)
    store.drain()
    clock.now += 30
    store.drain()  # idle push: the total's last sent time moves to NOW + 30
    clock.now += 30
    strike(store, NOW + 29, 8)  # older than that last sent time
    sent = {
        labels["__name__"]: samples
        for labels, samples in store.drain()
        if labels["__name__"] == "weatherflow_evt_strike_events_total"
    }
    assert sent["weatherflow_evt_strike_events_total"][-1][0] == 2.0


def test_counters_record_when_they_were_created():
    clock = Clock()
    store = make_store(clock=clock, stale_after=900)
    strike(store, NOW - 5, 8)
    store.add_point("weatherflow_obs", TAGS, {"lightning_strike_count": 2}, NOW - 5)
    assert one(store, "weatherflow_evt_strike_events_created") == NOW
    assert one(store, "weatherflow_evt_strike_distance_km_created") == NOW  # one for all buckets
    assert one(store, "weatherflow_obs_lightning_strike_count_created") == NOW
    clock.now += 3600
    store.prune()
    strike(store, clock.now, 8)
    assert one(store, "weatherflow_evt_strike_events_created") == NOW  # unchanged, not pruned
    assert "# TYPE weatherflow_evt_strike_events_created gauge" in store.exposition()
