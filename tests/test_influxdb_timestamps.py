"""Point.time() in influxdb-client raises ValueError on a float, which made
every write of a point with a float epoch time fail."""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

# config.py requires the API token at import time; no network calls are made
os.environ.setdefault("WEATHERFLOW_COLLECTOR_API_TOKEN", "test-token")

from influxdb_client import Point  # noqa: E402

from storage.influxdb import point_seconds  # noqa: E402


def test_float_timestamps_become_whole_seconds_point_time_accepts():
    assert point_seconds(1795906790.0) == 1795906790
    assert point_seconds(1795906790.9) == 1795906790
    # The value that failed before is now accepted.
    Point("m").field("f", 1).time(point_seconds(1795906790.0), write_precision="s").to_line_protocol()


def test_other_timestamps_pass_through():
    assert point_seconds(1795906790) == 1795906790
    assert isinstance(point_seconds(None), int)
