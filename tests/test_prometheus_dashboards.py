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
