"""The Prometheus dashboards match their generator and are well formed."""

import importlib.util
import json
import pathlib

ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "build_prometheus_dashboards.py"
DASHBOARD_DIR = ROOT / "grafana" / "dashboards" / "prometheus"
ALLOWED_DATASOURCES = {"${datasource}", "${infra_datasource}", "${logs_datasource}"}


def load_builder():
    spec = importlib.util.spec_from_file_location("build_prometheus_dashboards", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_dashboards_are_up_to_date():
    builder = load_builder()
    expected = {path: board for path, board in builder.outputs()}
    on_disk = set(DASHBOARD_DIR.rglob("*.json"))
    assert on_disk == set(expected), "run python3 scripts/build_prometheus_dashboards.py"
    for path, board in expected.items():
        assert json.loads(path.read_text(encoding="utf-8")) == board, (
            f"{path.name} is stale; run python3 scripts/build_prometheus_dashboards.py"
        )


def test_dashboards_are_well_formed():
    builder = load_builder()
    uids = set()
    for path in sorted(DASHBOARD_DIR.rglob("*.json")):
        dashboard = json.loads(path.read_text(encoding="utf-8"))
        assert dashboard["uid"] not in uids
        uids.add(dashboard["uid"])
        ids = [panel["id"] for panel in dashboard["panels"]]
        assert len(ids) == len(set(ids))
        variables = {v["name"] for v in dashboard["templating"]["list"]}
        for panel in dashboard["panels"]:
            for target in panel.get("targets", []):
                expr = target["expr"]
                assert expr.count("(") == expr.count(")"), expr
                assert expr.count("{") == expr.count("}"), expr
                uid = target["datasource"]["uid"]
                assert uid in ALLOWED_DATASOURCES, uid
                assert uid.strip("${}") in variables, (path.name, uid)
    assert len(uids) == 2 * len(builder.DASHBOARDS)


def test_imperial_set_converts_units_and_links_only_to_itself():
    builder = load_builder()
    metric = builder.current_conditions(builder.Units(False))
    imperial = builder.current_conditions(builder.Units(True))
    assert imperial["uid"] == metric["uid"] + "-imperial"
    assert imperial["links"][0]["tags"][-1] == "imperial"
    temperature = imperial["panels"][1]
    assert temperature["title"] == "Temperature"
    assert temperature["fieldConfig"]["defaults"]["unit"] == "fahrenheit"
    assert temperature["targets"][0]["expr"].endswith("* 1.8 + 32)")
    assert metric["panels"][1]["fieldConfig"]["defaults"]["unit"] == "celsius"


def test_temperature_differences_are_not_offset():
    builder = load_builder()
    units = builder.Units(True)
    assert units.temp_delta("x") == "((x) * 1.8)"
    assert units.temp("x") == "((x) * 1.8 + 32)"
    assert builder.Units(False).temp("x") == "x"


def _exprs(board):
    return [t["expr"] for p in board["panels"] for t in p.get("targets", [])]


def test_counters_use_reset_aware_minute_deltas_not_increase():
    builder = load_builder()
    units = builder.Units(False)
    for build in (builder.rain_and_lightning, builder.today_so_far, builder.overview, builder.historical):
        for expr in _exprs(build(units)):
            if "_total" in expr or "_bucket" in expr or "_samples_" in expr:
                assert "increase(" not in expr, expr
                assert "last_over_time(" in expr and "offset 1m" in expr, expr


def test_rain_today_falls_back_to_the_total_since_local_midnight():
    builder = load_builder()
    assert "weatherflow_obs_rain_accumulated_total" in builder.RAIN_TODAY
    assert "@ end()" in builder.RAIN_TODAY


def test_comparison_dashboards_follow_the_source_selector():
    builder = load_builder()
    for build in (builder.forecast, builder.forecast_vs_observed):
        board = build(builder.Units(False))
        assert "collector_type" in {v["name"] for v in board["templating"]["list"]}
        assert not any('collector_type="primary"' in e for e in _exprs(board))


def test_system_stats_lets_users_pick_job_and_log_label():
    builder = load_builder()
    board = builder.system_stats(builder.Units(False))
    names = {v["name"] for v in board["templating"]["list"]}
    assert {"job", "log_label", "container"} <= names
    exprs = _exprs(board)
    assert all('job="weatherflow-collector"' not in e for e in exprs)
    assert any('$log_label="$container"' in e for e in exprs)


def test_counter_fallback_requires_a_recent_creation_time():
    builder = load_builder()
    expr = builder.counted('weatherflow_evt_strike_distance_km_bucket{station_name=~"$station_name"}', "5m", by="le")
    assert 'weatherflow_evt_strike_distance_km_created{station_name=~"$station_name"}' in expr
    assert "ignoring (le)" in expr and "> time() - 3600" in expr
    assert builder._created_selector("weatherflow_obs_rain_accumulated_total{a=\"b\"}") == (
        'weatherflow_obs_rain_accumulated_created{a="b"}'
    )


def test_module_counters_keep_remote_copies_out_of_the_scraped_side():
    builder = load_builder()
    expr = builder._per_module("weatherflow_system_metrics_errors", 'job=~"$job"')
    scraped, remote = expr.split(" or on (module_name, metric_name) ")
    assert 'job=~"$job",job!=""' in scraped
    assert 'job=""' in remote
