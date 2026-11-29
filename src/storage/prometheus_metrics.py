"""Turn the collector's storage events into Prometheus series.

The collector publishes each reading as an InfluxDB-shaped point: a
measurement, tags, fields and a timestamp. This module maps every numeric
field to a gauge named <measurement>_<field>, with the tags as labels, for
example weatherflow_obs_air_temperature{station_name="...", ...}.

Prometheus stores one value per series per instant, so a few measurements are
reshaped:

- Hourly and daily forecasts are stamped with the current time and labelled
  with how far ahead they are (hours_ahead, days_ahead), instead of being
  written at future timestamps.
- Current forecasts and REST stats describe the present, so they are stamped
  with the current time.
- Observations keep their own timestamps. Ones older than the configured
  maximum age, such as a history import, are skipped.
- Each observation measurement also gets <measurement>_observed_timestamp_seconds,
  the time of its latest reading, so dashboards can show how old the data is
  even when Prometheus scrapes the endpoint, which carries no timestamps.
- Per-reading counts, such as lightning strikes, also get a running total,
  <measurement>_<field>_total, that grows once per new reading. Summing the
  gauge over time would count a held value once per scrape.
- Events (lightning strikes, rain starting) get <measurement>_events_total,
  one per new event.
- Each strike's distance also goes into a histogram,
  weatherflow_evt_strike_distance_km, for strike-distance heat maps.
- Rapid wind readings (every few seconds, faster than a scrape) add to a
  summary, weatherflow_rapid_wind_wind_speed_samples, so
  increase(_sum) / increase(_count) averages every reading over any range.
- The device's sensor_status bitmask is also split into one 0/1 gauge per
  flag, weatherflow_device_status_sensor_<flag>, plus
  weatherflow_device_status_sensors_ok, since PromQL has no bitwise operators.
- Text fields such as forecast conditions and icons become info series,
  <measurement>_<field>_info{value="..."} 1, holding only the latest value.

It is standard library only, so it can be tested without the web stack.
"""

import math
import os
import re
import struct
import threading
import time

SNAPSHOT_MEASUREMENTS = {
    "weatherflow_forecast_current",
    "weatherflow_stats",
}
FORECAST_HOURLY = "weatherflow_forecast_hourly"
FORECAST_DAILY = "weatherflow_forecast_daily"
FORECAST_HOURLY_DROPPED_LABELS = {"number_of_days_out", "local_day"}

SKIPPED_FIELDS = {"timestamp", "time"}

# Fields that count events in each reading; each also gets a running total.
COUNTED_FIELDS = {
    # rain_accumulated is the rain in each reading's interval, so its total
    # gives rain over any range: increase(..._rain_accumulated_total[1d]).
    "weatherflow_obs": {"lightning_strike_count", "rain_accumulated"},
}
OBSERVED_TIMESTAMP_SUFFIX = "observed_timestamp_seconds"

# Event measurements; each new event adds one to <measurement>_events_total.
EVENT_MEASUREMENTS = {"weatherflow_evt_strike", "weatherflow_evt_precip"}

# Fields also recorded as histograms: measurement -> field -> (name, bounds).
# The strike bounds are the distances, in km, a Tempest reports, so each
# bucket holds one reported distance.
HISTOGRAM_FIELDS = {
    "weatherflow_evt_strike": {
        "distance": (
            "weatherflow_evt_strike_distance_km",
            (1, 5, 6, 8, 10, 12, 13, 14, 17, 20, 24, 27, 31, 34, 37, 40),
        ),
    },
}

# Fields that change faster than a scrape: measurement -> field -> summary name.
SUMMED_FIELDS = {
    "weatherflow_rapid_wind": {"wind_speed": "weatherflow_rapid_wind_wind_speed_samples"},
}

# Bits of the device's sensor_status (WeatherFlow UDP API, device_status).
DEVICE_STATUS = "weatherflow_device_status"
SENSOR_STATUS_FLAGS = {
    "lightning_failed": 0x1,
    "lightning_noise": 0x2,
    "lightning_disturber": 0x4,
    "pressure_failed": 0x8,
    "temperature_failed": 0x10,
    "rh_failed": 0x20,
    "wind_failed": 0x40,
    "precip_failed": 0x80,
    "light_uv_failed": 0x100,
    "power_booster_detected": 0x200,
    "power_booster_depleted": 0x8000,
    "power_booster_shore_power": 0x10000,
}
SENSOR_FAILURE_MASK = 0x1FF  # the sensor bits; the rest describe power

# Text fields kept as info series. Others (serial numbers, firmware strings)
# are already labels or not useful, so they stay dropped.
INFO_FIELDS = {
    "conditions",
    "icon",
    "precip_icon",
    "precip_type",
    "pressure_trend",
    "wind_direction_cardinal",
}

# Measurements with derived series (histograms, summaries, event totals),
# which count each reading once and so need replay protection.
DERIVED_MEASUREMENTS = EVENT_MEASUREMENTS | set(HISTOGRAM_FIELDS) | set(SUMMED_FIELDS)
_READINGS_PREFIX = "__readings__:"  # replay-tracking keys; never exposed

# Prometheus' staleness marker, a NaN with this exact bit pattern. Remote write
# receivers treat it as "this series ended" instead of holding its last value.
STALE_NAN = struct.unpack("<d", struct.pack("<Q", 0x7FF0000000000002))[0]

_PROCESS_START = time.time()

# Readings stamped this far in the future are treated as clock skew.
FUTURE_TOLERANCE_SECONDS = 300
# Most future-dated reading times remembered per running total, so a replay of
# one is not counted again. Older entries expire with max_sample_age first.
FUTURE_READINGS_KEPT = 1024

_INVALID_NAME = re.compile(r"[^a-zA-Z0-9_:]")
_INVALID_LABEL = re.compile(r"[^a-zA-Z0-9_]")


def metric_name(measurement, field):
    name = _INVALID_NAME.sub("_", f"{measurement}_{field}")
    if name[0].isdigit():
        name = "_" + name
    return name


def label_name(key):
    name = _INVALID_LABEL.sub("_", str(key))
    if name[0].isdigit():
        name = "_" + name
    if name.startswith("__"):
        name = "tag" + name  # names starting with __ are reserved
    return name


def sample_value(value):
    """Return a finite float for numeric and boolean values, else None."""
    if isinstance(value, bool):
        return 1.0 if value else 0.0
    if isinstance(value, (int, float)):
        value = float(value)
        return value if math.isfinite(value) else None
    return None


def epoch_seconds(timestamp):
    if timestamp is None:
        return None
    if isinstance(timestamp, bool):
        return None
    if isinstance(timestamp, (int, float)):
        return float(timestamp)
    if hasattr(timestamp, "timestamp"):  # datetime
        return float(timestamp.timestamp())
    try:
        return float(timestamp)
    except (TypeError, ValueError):
        return None


def escape_label_value(value):
    return value.replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def format_value(value):
    return repr(float(value))


def format_bound(bound):
    return "+Inf" if math.isinf(bound) else repr(float(bound))


def _exposition_order(item):
    """Sort by name and labels, with histogram buckets in increasing le order.

    Plain string order would put le="+Inf" first and "10.0" before "5.0".
    """
    (name, labels), _entry = item
    if name.endswith("_created"):
        # After its family (_bucket, _count, _sum), so the family stays together.
        return (name[: -len("_created")] + "~created", labels, 0.0)
    if name.endswith("_bucket"):
        le = dict(labels).get("le")
        if le is not None:
            rest = tuple(pair for pair in labels if pair[0] != "le")
            return (name, rest, math.inf if le == "+Inf" else float(le))
    return (name, labels, 0.0)


def process_exposition():
    """The collector's own process metrics, for the scrape endpoint.

    process_start_time_seconds lets dashboards count restarts with changes().
    """
    times = os.times()
    lines = [
        "# TYPE process_start_time_seconds gauge",
        f"process_start_time_seconds {format_value(_PROCESS_START)}",
        "# TYPE process_cpu_seconds_total counter",
        f"process_cpu_seconds_total {format_value(times.user + times.system)}",
    ]
    try:
        with open("/proc/self/statm") as statm:
            pages = int(statm.read().split()[1])
        rss = pages * os.sysconf("SC_PAGE_SIZE")
        lines += [
            "# TYPE process_resident_memory_bytes gauge",
            f"process_resident_memory_bytes {format_value(rss)}",
        ]
    except (OSError, ValueError, IndexError, AttributeError):
        pass  # not Linux
    return "\n".join(lines) + "\n"


class MetricStore:
    """Latest value per series, plus a queue of samples for remote write."""

    def __init__(
        self,
        *,
        drop_labels=(),
        max_series=10000,
        stale_after=900,
        max_sample_age=600,
        primary_source=None,
        queue_samples=False,
        max_queued_samples=100000,
        clock=time.time,
        logger=None,
    ):
        self.drop_labels = set(drop_labels)
        self.max_series = max_series
        self.stale_after = stale_after
        self.max_sample_age = max_sample_age
        self.primary_source = primary_source
        self.queue_samples = queue_samples
        self.max_queued_samples = max_queued_samples
        self.clock = clock
        self.logger = logger
        self._lock = threading.Lock()
        # key -> [value, order_ts, updated_at]; key = (name, ((label, value), ...))
        self._latest = {}
        self._queue = []  # (key, value, timestamp_ms)
        self._last_sent = {}  # key -> timestamp_ms
        self._warned_full = False
        self._warned_queue = False
        self._warned_future = False
        self._counter_names = set()
        self._family_types = {}  # histogram/summary base name -> type
        self._created_names = set()  # <counter>_created series names
        # (info name, labels without value) -> key of the current info series
        self._info_current = {}
        # retired info series key -> timestamp (ms) of its staleness marker
        self._stale_ts = {}
        # total key -> set of future-dated reading times counted into it
        self._counted_reading = {}

    # Input

    def add_event(self, data):
        if data.get("data_type", "single") == "batch":
            self.add_batch(data.get("batch_data") or [])
        else:
            self.add_point(
                data.get("measurement"),
                data.get("tags") or {},
                data.get("fields") or {},
                data.get("timestamp"),
            )

    def add_batch(self, batch):
        points = [p for p in batch if isinstance(p, (list, tuple)) and len(p) == 4]

        # Apply oldest first, so a batch of history settles on its latest point.
        def order(point):
            ts = epoch_seconds(point[3])
            return math.inf if ts is None else ts

        for measurement, tags, fields, timestamp in sorted(points, key=order):
            self.add_point(measurement, tags, fields, timestamp)

    def add_point(self, measurement, tags, fields, timestamp=None):
        if not measurement or not isinstance(tags, dict) or not isinstance(fields, dict):
            return
        now = self.clock()
        ts = epoch_seconds(timestamp)
        # A reading's own time, kept even when the sample time is corrected,
        # so a repeat of the same reading is never counted twice.
        reading_ts = ts
        corrected = False  # True when a future-dated time was replaced by the clock
        labels = {
            label_name(k): str(v)
            for k, v in tags.items()
            if v is not None and k not in self.drop_labels
        }

        if measurement == FORECAST_HOURLY:
            if ts is None:
                return
            hours_ahead = round((ts - now) / 3600)
            if hours_ahead < 0:
                return
            for key in FORECAST_HOURLY_DROPPED_LABELS:
                labels.pop(key, None)
            labels["hours_ahead"] = str(hours_ahead)
            sample_ts, order_ts = now, now
        elif measurement == FORECAST_DAILY:
            if ts is None or ts < now:
                return
            labels["days_ahead"] = str(int((ts - now) // 86400))
            sample_ts, order_ts = now, now
        elif measurement in SNAPSHOT_MEASUREMENTS:
            sample_ts, order_ts = now, now
        else:
            if ts is None or ts > now + FUTURE_TOLERANCE_SECONDS:
                corrected = ts is not None
                ts = now
            if now - ts > self.max_sample_age:
                return
            sample_ts, order_ts = ts, ts
        if reading_ts is None:
            reading_ts = sample_ts

        label_sets = [labels]
        if self.primary_source and labels.get("collector_type") == self.primary_source:
            label_sets.append({**labels, "collector_type": "primary"})
        is_observation = measurement not in SNAPSHOT_MEASUREMENTS and measurement not in (
            FORECAST_HOURLY,
            FORECAST_DAILY,
        )
        counted = COUNTED_FIELDS.get(measurement, set())

        with self._lock:
            for label_set in label_sets:
                label_items = tuple(sorted(label_set.items()))
                # _record compares sample times, which the clock replaces for a
                # future-dated reading, so a replay of one could look new,
                # including one that falls back inside the tolerance later on.
                # Skip a replay of a future-dated reading already counted, so it
                # neither counts again nor moves the series past later readings.
                if self._is_counted_replay(measurement, counted, fields, label_items, reading_ts):
                    continue
                if self._is_derived_replay(measurement, label_items, reading_ts):
                    continue
                # Whether this is a reading newer than the last one; histograms,
                # summaries and event totals count each reading once.
                is_new_reading = False
                if is_observation:
                    name = metric_name(measurement, OBSERVED_TIMESTAMP_SUFFIX)
                    is_new_reading = self._record(
                        (name, label_items), sample_ts, sample_ts, order_ts, now
                    )
                for field, raw in fields.items():
                    if field in SKIPPED_FIELDS:
                        continue
                    if isinstance(raw, str):
                        if field in INFO_FIELDS and raw:
                            self._record_info(
                                metric_name(measurement, field) + "_info",
                                label_items,
                                raw,
                                sample_ts,
                                order_ts,
                                now,
                            )
                        continue
                    value = sample_value(raw)
                    if value is None:
                        continue
                    name = metric_name(measurement, field)
                    is_new = self._record((name, label_items), value, sample_ts, order_ts, now)
                    if field in counted and is_new:
                        total_key = (name + "_total", label_items)
                        if (
                            self._add_to_total(total_key, value, sample_ts, order_ts, now)
                            and corrected
                        ):
                            self._remember_future_reading(total_key, reading_ts, now)
                    if is_new_reading:
                        histogram = HISTOGRAM_FIELDS.get(measurement, {}).get(field)
                        if histogram:
                            self._observe_histogram(
                                *histogram, label_items, value, sample_ts, order_ts, now
                            )
                        summary = SUMMED_FIELDS.get(measurement, {}).get(field)
                        if summary:
                            self._observe_summary(
                                summary, label_items, value, sample_ts, order_ts, now
                            )
                    if measurement == DEVICE_STATUS and field == "sensor_status":
                        self._record_sensor_flags(label_items, value, sample_ts, order_ts, now)
                if measurement in EVENT_MEASUREMENTS and is_new_reading:
                    self._add_to_total(
                        (metric_name(measurement, "events_total"), label_items),
                        1.0,
                        sample_ts,
                        order_ts,
                        now,
                    )
                # A future-dated reading gets the clock's time, so a replay of it
                # later would look new; remember it so derived series count it once.
                if corrected and is_new_reading and measurement in DERIVED_MEASUREMENTS:
                    self._remember_future_reading(
                        (_READINGS_PREFIX + measurement, label_items), reading_ts, now
                    )

    # Derived series

    def _observe_histogram(self, base, bounds, label_items, value, sample_ts, order_ts, now):
        self._family_types[base] = "histogram"
        for bound in (*bounds, math.inf):
            key = (
                base + "_bucket",
                tuple(sorted((*label_items, ("le", format_bound(bound))))),
            )
            # Every bucket exists from the first event, so heat maps see zeros.
            increment = 1.0 if value <= bound else 0.0
            self._add_to_total(key, increment, sample_ts, order_ts, now)
        self._add_to_total((base + "_sum", label_items), value, sample_ts, order_ts, now)
        self._add_to_total((base + "_count", label_items), 1.0, sample_ts, order_ts, now)

    def _observe_summary(self, base, label_items, value, sample_ts, order_ts, now):
        self._family_types[base] = "summary"
        self._add_to_total((base + "_sum", label_items), value, sample_ts, order_ts, now)
        self._add_to_total((base + "_count", label_items), 1.0, sample_ts, order_ts, now)

    def _record_sensor_flags(self, label_items, value, sample_ts, order_ts, now):
        status = int(value)
        for flag, bit in SENSOR_STATUS_FLAGS.items():
            name = metric_name(DEVICE_STATUS, f"sensor_{flag}")
            flag_value = 1.0 if status & bit else 0.0
            self._record((name, label_items), flag_value, sample_ts, order_ts, now)
        ok = 0.0 if status & SENSOR_FAILURE_MASK else 1.0
        name = metric_name(DEVICE_STATUS, "sensors_ok")
        self._record((name, label_items), ok, sample_ts, order_ts, now)

    def _record_info(self, name, label_items, text, sample_ts, order_ts, now):
        """Keep one info series per label set: the latest text value."""
        base = (name, label_items)
        key = (name, tuple(sorted((*label_items, ("value", text)))))
        previous = self._info_current.get(base)
        if previous is not None and previous != key:
            entry = self._latest.get(previous)
            if entry is not None and order_ts < entry[1]:
                return  # older than the value we hold
            self._latest.pop(previous, None)
            # End the old series for remote write receivers too; without a
            # staleness marker they keep returning it until their lookback ends.
            self._enqueue_stale(previous, sample_ts)
        # A value that comes back must follow its own staleness marker, or a
        # remote write receiver would end up treating it as stale too.
        sample_ms = int(sample_ts * 1000)
        stale_ms = self._stale_ts.pop(key, None)
        if stale_ms is not None and key not in self._latest:
            sample_ms = max(sample_ms, stale_ms + 1)
        if self._record(key, 1.0, sample_ts, order_ts, now, sample_ms) or key in self._latest:
            self._info_current[base] = key

    def _is_derived_replay(self, measurement, label_items, reading_ts):
        if measurement not in DERIVED_MEASUREMENTS:
            return False
        key = (_READINGS_PREFIX + measurement, label_items)
        return reading_ts in self._counted_reading.get(key, ())

    def _is_counted_replay(self, measurement, counted, fields, label_items, reading_ts):
        for field in counted:
            if field not in fields:
                continue
            total_key = (metric_name(measurement, field) + "_total", label_items)
            if reading_ts in self._counted_reading.get(total_key, ()):
                return True
        return False

    def _remember_future_reading(self, total_key, reading_ts, now):
        seen = self._counted_reading.setdefault(total_key, set())
        seen.add(reading_ts)
        if len(seen) <= FUTURE_READINGS_KEPT:
            return
        # A repeat older than max_sample_age is dropped before it is counted.
        cutoff = now - self.max_sample_age
        seen.difference_update({t for t in seen if t < cutoff})
        while len(seen) > FUTURE_READINGS_KEPT:
            seen.discard(min(seen))
            if not self._warned_future and self.logger:
                self.logger.warning(
                    "Prometheus output is seeing many future-dated readings; "
                    "check the station's clock"
                )
                self._warned_future = True

    def _has_room(self):
        if len(self._latest) < self.max_series:
            return True
        if not self._warned_full and self.logger:
            self.logger.warning(
                f"Prometheus output holds {self.max_series} series; "
                "new series are being dropped."
            )
            self._warned_full = True
        return False

    def _record(self, key, value, sample_ts, order_ts, now, sample_ms=None):
        """Store a value; returns True when it is a newer reading than the last."""
        current = self._latest.get(key)
        if current is None:
            if not self._has_room():
                return False
        elif order_ts < current[1]:
            return False  # older than what we already have
        is_new = current is None or order_ts > current[1]
        self._latest[key] = [value, order_ts, now]
        if sample_ms is None:
            self._enqueue(key, value, sample_ts)
        else:
            self._enqueue_ms(key, value, sample_ms)
        return is_new

    def _add_to_total(self, key, increment, sample_ts, order_ts, now):
        """Add to a running total; returns False when there was no room for it."""
        current = self._latest.get(key)
        if current is None and not self._has_room():
            return False
        total = (current[0] if current else 0.0) + increment
        self._latest[key] = [total, order_ts, now]
        self._counter_names.add(key[0])
        self._enqueue(key, total, sample_ts)
        if current is None:
            self._note_created(key, sample_ts, order_ts, now)
        return True

    def _note_created(self, key, sample_ts, order_ts, now):
        """Record when a counter started, as OpenMetrics' <name>_created does.

        A counter seen with no earlier value is either new (count it all) or
        back after a collection gap (count none of it); the creation time is
        what tells the two apart. Histogram buckets share one per label set.
        """
        name, labels = key
        base = name
        for suffix in ("_total", "_bucket", "_sum", "_count"):
            if name.endswith(suffix):
                base = name[: -len(suffix)]
                break
        created = (base + "_created", tuple(pair for pair in labels if pair[0] != "le"))
        if created in self._latest:
            return
        self._created_names.add(created[0])
        self._latest[created] = [now, order_ts, now]
        self._enqueue(created, now, sample_ts)

    def _enqueue_stale(self, key, sample_ts):
        """Queue a staleness marker after the series' last queued or sent sample."""
        if not self.queue_samples:
            return
        last = max(
            [self._last_sent.get(key, -1)] + [ts for k, _v, ts in self._queue if k == key]
        )
        stale_ms = max(int(sample_ts * 1000), last + 1)
        self._stale_ts[key] = stale_ms
        self._enqueue_ms(key, STALE_NAN, stale_ms)

    def _enqueue(self, key, value, sample_ts):
        self._enqueue_ms(key, value, int(sample_ts * 1000))

    def _enqueue_ms(self, key, value, ts_ms):
        if self.queue_samples:
            if len(self._queue) >= self.max_queued_samples:
                del self._queue[: len(self._queue) // 10 or 1]
                if not self._warned_queue and self.logger:
                    self.logger.warning(
                        "Prometheus remote write queue is full; dropping the "
                        "oldest samples."
                    )
                    self._warned_queue = True
            self._queue.append((key, value, ts_ms))

    # Output

    def prune(self):
        cutoff = self.clock() - self.stale_after
        with self._lock:
            # Counters (totals, histograms, summaries) stay for the life of the
            # process. Dropping an idle one would restart it at the next event,
            # and a restarted count of 1 after an earlier 1 looks like no change.
            for key in [
                k
                for k, v in self._latest.items()
                if v[2] < cutoff and k[0] not in self._counter_names and k[0] not in self._created_names
            ]:
                del self._latest[key]
                self._last_sent.pop(key, None)
                self._counted_reading.pop(key, None)
            for base in [b for b, k in self._info_current.items() if k not in self._latest]:
                del self._info_current[base]
            # Retired series (replaced info values) keep a last-sent time only
            # until their staleness marker is sent.
            queued = {k for k, _v, _ts in self._queue}
            for key in [k for k in self._last_sent if k not in self._latest and k not in queued]:
                del self._last_sent[key]
            stale_cutoff_ms = (self.clock() - self.stale_after) * 1000
            for key in [k for k, ts in self._stale_ts.items() if ts < stale_cutoff_ms]:
                del self._stale_ts[key]
            # A remembered future-dated reading older than max_sample_age is
            # dropped as too old before replay tracking matters.
            age_cutoff = self.clock() - self.max_sample_age
            for key in [
                k
                for k, seen in self._counted_reading.items()
                if k[0].startswith(_READINGS_PREFIX) and (not seen or max(seen) < age_cutoff)
            ]:
                del self._counted_reading[key]

    def series_count(self):
        with self._lock:
            return len(self._latest)

    def exposition(self):
        """Render current values in the Prometheus text format."""
        self.prune()
        with self._lock:
            items = sorted(self._latest.items(), key=_exposition_order)
        lines = []
        current_family = None
        for (name, labels), (value, _order, _updated) in items:
            family, kind = self._family(name)
            if family != current_family:
                lines.append(f"# TYPE {family} {kind}")
                current_family = family
            if labels:
                rendered = ",".join(
                    f'{k}="{escape_label_value(v)}"' for k, v in labels
                )
                lines.append(f"{name}{{{rendered}}} {format_value(value)}")
            else:
                lines.append(f"{name} {format_value(value)}")
        return "\n".join(lines) + "\n" if lines else ""

    def _family(self, name):
        """(metric family, TYPE) for a series name."""
        for suffix in ("_bucket", "_sum", "_count"):
            if name.endswith(suffix):
                base = name[: -len(suffix)]
                kind = self._family_types.get(base)
                if kind and (suffix != "_bucket" or kind == "histogram"):
                    return base, kind
        return name, "counter" if name in self._counter_names else "gauge"

    def drain(self):
        """Take queued samples as [(labels, [(value, ts_ms), ...]), ...].

        Samples at or before the last one sent for a series are dropped, since
        receivers reject out-of-order samples.
        """
        with self._lock:
            queued, self._queue = self._queue, []
            self._warned_queue = False
            by_key = {}
            for key, value, ts_ms in queued:
                by_key.setdefault(key, {})[ts_ms] = value
            series = []
            emitted = set()
            for key, samples in by_key.items():
                last = self._last_sent.get(key, -1)
                kept = sorted((ts, v) for ts, v in samples.items() if ts > last)
                if not kept:
                    continue
                self._last_sent[key] = kept[-1][0]
                emitted.add(key)
                name, labels = key
                series.append(
                    ({"__name__": name, **dict(labels)}, [(v, ts) for ts, v in kept])
                )
            # Counters only change when events happen. Resend their current
            # value on every push, as a scrape would see it, so receivers hold
            # a continuous series and per-interval differences stay exact.
            if self.queue_samples:
                now_ms = int(self.clock() * 1000)
                for key, (value, _order, _updated) in self._latest.items():
                    # <counter>_created needs no resend: dashboards only look
                    # for a recent creation time, sent when the counter starts.
                    if key[0] not in self._counter_names or key in emitted:
                        continue
                    if now_ms <= self._last_sent.get(key, -1):
                        continue
                    self._last_sent[key] = now_ms
                    name, labels = key
                    series.append(({"__name__": name, **dict(labels)}, [(value, now_ms)]))
        return series

    def requeue(self, series):
        """Put samples back after a failed push, so the next push retries them."""
        with self._lock:
            restored = []
            for labels, samples in series:
                name = labels["__name__"]
                key = (name, tuple(sorted((k, v) for k, v in labels.items() if k != "__name__")))
                first = min(ts for _v, ts in samples)
                if self._last_sent.get(key, -1) >= first:
                    self._last_sent[key] = first - 1
                restored.extend((key, v, ts) for v, ts in samples)
            self._queue = (restored + self._queue)[-self.max_queued_samples :]
