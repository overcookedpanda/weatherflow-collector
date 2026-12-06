# weatherflow-collector

![CodeRabbit Pull Request Reviews](https://img.shields.io/coderabbit/prs/github/overcookedpanda/weatherflow-collector?utm_source=oss&utm_medium=github&utm_campaign=overcookedpanda%2Fweatherflow-collector&labelColor=171717&color=FF570A&link=https%3A%2F%2Fcoderabbit.ai&label=CodeRabbit+Reviews)

Collects data from a [WeatherFlow Tempest](https://tempest.earth) weather
station (local UDP broadcast, the Tempest websocket and REST APIs, including
forecasts) and stores it for Grafana dashboards: current conditions, rain and
lightning (with a strike-distance heat map), forecast vs observed, and more.

This is a maintained, hardened fork of
[lux4rd0/weatherflow-collector](https://github.com/lux4rd0/weatherflow-collector)
by Dave Schmid, which has had no commits since July 2024. All credit for the
original design, collectors and dashboards goes to him. It also carries the
station metadata retry fix and a field fix from
[jay23606/weatherflow-collector](https://github.com/jay23606/weatherflow-collector).
See [NOTICE](NOTICE) for what changed, and
[docs/UPSTREAM_README.md](docs/UPSTREAM_README.md) for the original
documentation, which still describes most settings.

## What's different here

- **Hardened image:** multi-stage build on
  [Docker Hardened Images](https://docs.docker.com/dhi/) Python 3.15, with no
  shell or package manager at runtime, nonroot, and run with a read-only root
  filesystem and no capabilities.
- **Signed releases:** images on GHCR with SBOM and provenance attestations,
  signed keyless with cosign.
- **Smaller surface:** the export processor, file storage and a private
  plugin import (which stopped source builds from starting) are gone. The
  websocket server is now off by default and listens only on localhost.
- **Prometheus output (opt in):** a scrape endpoint, remote write (Amazon
  Managed Service for Prometheus with SigV4, Grafana Cloud, Mimir), or both,
  beside InfluxDB or instead of it.
- **Upkeep:** CI with lint, tests, a secret scan and an image vulnerability
  scan; Dependabot for Python, base images and Actions.

## Quick start

1. Create a personal access token at tempestwx.com (Settings, Data
   Authorizations).
2. Copy the examples and fill in your values:

   ```sh
   cp .env.example .env
   cp compose.example.yaml compose.yaml
   ```

3. Start it and check the logs:

   ```sh
   docker compose up -d
   docker compose logs -f weatherflow-collector
   ```

The collector needs host networking to hear the hub's UDP broadcast on port
50222. By default it writes to InfluxDB v2, and the dashboards in
`grafana/dashboards` use InfluxQL against that bucket. Nothing changes for
InfluxDB users unless they turn on the outputs below.

## Migrating from upstream 5.1.55

- **The websocket server is off by default** and, when enabled, binds to
  `127.0.0.1` instead of all interfaces. Set
  `WEATHERFLOW_COLLECTOR_PROVIDER_WEBSOCKET_SERVER_ENABLED=True` to turn it back
  on (see [Websocket server](#websocket-server) for the host, port and origin
  settings).
- **The working directory moved** from `/app/weatherflow-collector` to `/app`,
  so config now lives in `/app/conf`. Mounts at `/app/weatherflow-collector/conf`
  are no longer used; mount your config at `/app/conf` instead. The image runs
  as UID 65532, so make that directory writable by it before starting (for a bind
  mount, `chown -R 65532:65532` the host directory so existing files in it are
  covered too), or the collector cannot read or write its station metadata
  cache and resets its settings.

## Prometheus output

Off by default. It runs beside InfluxDB, or on its own if you set
`WEATHERFLOW_COLLECTOR_STORAGE_INFLUXDB_ENABLED=False` (InfluxDB settings are
then not required). Turn on either output, or both.

**Scrape endpoint:** serves `/metrics` for a Prometheus or Grafana Alloy
scraper.

```sh
WEATHERFLOW_COLLECTOR_STORAGE_PROMETHEUS_SCRAPE_ENABLED=True
WEATHERFLOW_COLLECTOR_STORAGE_PROMETHEUS_SCRAPE_HOST=127.0.0.1   # default
WEATHERFLOW_COLLECTOR_STORAGE_PROMETHEUS_SCRAPE_PORT=9110        # default
```

It has no authentication. With host networking, setting the host to `0.0.0.0`
or a LAN address lets anyone on that network read your weather data.

**Remote write:** pushes new samples every 30 seconds.

```sh
WEATHERFLOW_COLLECTOR_STORAGE_PROMETHEUS_REMOTE_WRITE_ENABLED=True
WEATHERFLOW_COLLECTOR_STORAGE_PROMETHEUS_REMOTE_WRITE_URL=<REMOTE_WRITE_URL>
WEATHERFLOW_COLLECTOR_STORAGE_PROMETHEUS_REMOTE_WRITE_AUTH=sigv4  # none, sigv4, basic or bearer
```

- **Amazon Managed Service for Prometheus:** `AUTH=sigv4`, the workspace's
  remote write URL, `..._REMOTE_WRITE_SIGV4_REGION` (or `AWS_REGION`), and
  `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY` and, for temporary credentials,
  `AWS_SESSION_TOKEN`. Give that IAM identity only `aps:RemoteWrite` on the
  workspace.
- **Grafana Cloud or Mimir:** `AUTH=basic`, with
  `..._REMOTE_WRITE_USERNAME` (the instance ID) and `..._REMOTE_WRITE_PASSWORD`
  (an access policy token with metrics write).
- **Bearer token:** `AUTH=bearer` with `..._REMOTE_WRITE_BEARER_TOKEN`.

Credentials are read from the environment and never logged, and the URL must
use https when credentials are sent. Put them in `.env`, not in compose files.

**What you get:** each numeric field becomes a gauge named
`<measurement>_<field>`, such as `weatherflow_obs_air_temperature`, labelled
with the station, device and collector type. Hourly and daily forecasts get an
`hours_ahead` or `days_ahead` label instead of future timestamps. Station
coordinates, elevation and time zone are left out of the labels; change that
with `WEATHERFLOW_COLLECTOR_STORAGE_PROMETHEUS_DROP_LABELS`. History imported
with the REST import collector is not sent, since Prometheus stores rarely
accept old samples. Each observation type also gets
`<measurement>_observed_timestamp_seconds`, the time of its latest reading, and
lightning strikes and rain get running totals, `weatherflow_obs_lightning_strike_count_total`
and `weatherflow_obs_rain_accumulated_total` (mm), to use with `increase()`.

A few more series cover what the InfluxDB dashboards draw from raw events and
text:

| Series | Type | Use |
| --- | --- | --- |
| `weatherflow_evt_strike_distance_km` | histogram (`_bucket`, `_sum`, `_count`) | Strike-distance heat maps: `sum by (le) (increase(..._bucket[$__interval]))` |
| `weatherflow_evt_strike_events_total`, `weatherflow_evt_precip_events_total` | counter | Strikes and rain starts, one per event |
| `weatherflow_rapid_wind_wind_speed_samples` | summary (`_sum`, `_count`) | Average of every rapid wind reading over a range, not just the scraped ones: `increase(_sum[$__rate_interval]) / increase(_count[$__rate_interval])` (the range needs at least two scrapes) |
| `weatherflow_device_status_sensor_<flag>`, `weatherflow_device_status_sensors_ok` | gauge, 0 or 1 | The `sensor_status` bitmask split into flags (`lightning_failed`, `wind_failed`, ...), since PromQL has no bitwise operators |
| `<counter>_created` | gauge | When each counter, histogram or summary started (seconds since the epoch), so dashboards can tell a new counter from one back after a collection gap |
| `<measurement>_<field>_info{value="..."}` | gauge, always 1 | Latest text value of `conditions`, `icon`, `precip_type`, `precip_icon`, `pressure_trend` and `wind_direction_cardinal` |
| `process_start_time_seconds`, `process_cpu_seconds_total`, `process_resident_memory_bytes` | gauge, counter | The collector process; scrape endpoint only. `changes(process_start_time_seconds[$__range])` counts restarts |

Other settings, with defaults:

| Setting (prefix `WEATHERFLOW_COLLECTOR_STORAGE_PROMETHEUS_`) | Default |
| --- | --- |
| `REMOTE_WRITE_INTERVAL` (seconds) | 30 |
| `REMOTE_WRITE_TIMEOUT` (seconds) | 30 |
| `STALE_AFTER` (seconds without a reading before a series is dropped; keep it above the REST poll intervals) | 900, or twice the longest REST poll interval if that is more |
| `MAX_SAMPLE_AGE` (seconds; older observations are skipped; keep it above the REST observations interval) | 600, or twice the REST observations interval if that is more |
| `MAX_SERIES` | 10000 |

Prometheus versions of the dashboards are in `grafana/dashboards/prometheus`, matching the InfluxDB set: Overview, Current Conditions, Today So Far, Rain and Lightning (with the strike-distance heat map), Forecast, Forecast vs Observed, Historical, Device Details, Collector Health and System Stats. Import them into Grafana, then choose your Prometheus data source in each dashboard's Data source picker.

They come in two sets with different UIDs, each linking only to its own: `grafana/dashboards/prometheus/` in the units the Tempest reports (Celsius, m/s, mb, mm, km), and `grafana/dashboards/prometheus/imperial/` in Fahrenheit, mph, inHg, inches and miles, converted in the queries. Import the set you want.

System Stats also asks for a Prometheus data source with cAdvisor container metrics and a Loki data source with the collector container's logs, such as the ones Grafana Alloy sends to Grafana Cloud; its container panels and logs stay empty without them. Historical can only show what the Prometheus store holds, from when the Prometheus output was turned on. Device Details shows the station's `sensor_status` flags as reported; some firmware sets them while every reading is normal, so they are not drawn as failures.

The dashboards are built by `scripts/build_prometheus_dashboards.py`; edit that script and rerun it rather than editing the JSON, and a test checks the two match.

## Websocket server

Off by default. It rebroadcasts live rapid wind readings to websocket
clients, such as Grafana's websocket datasource, at
`ws://HOST:6789/<collector_type>/<device_id>`.

```sh
WEATHERFLOW_COLLECTOR_PROVIDER_WEBSOCKET_SERVER_ENABLED=True
WEATHERFLOW_COLLECTOR_PROVIDER_WEBSOCKET_SERVER_HOST=127.0.0.1   # default
WEATHERFLOW_COLLECTOR_PROVIDER_WEBSOCKET_SERVER_PORT=6789        # default
```

It has no authentication, and each message includes the station's name and
coordinates. Upstream it listened on all interfaces; here it listens only on
localhost. With host networking, setting the host to `0.0.0.0` or a LAN address
lets anyone on that network read the live feed, so do that only on a network
you trust. A sample datasource is in `grafana/datasources`; replace its
placeholder host.

Clients that send no `Origin` header, such as Grafana's WebSocket API
datasource, which connects from the Grafana server, can always connect.
Browsers always send one, so web pages are refused unless their origin is
listed, which stops another site open in your browser from reading the feed:

```sh
WEATHERFLOW_COLLECTOR_PROVIDER_WEBSOCKET_SERVER_ORIGINS=https://grafana.example.com
```

The InfluxDB overview dashboards (internal and external) have a live wind map
and wind speed and direction stats that read from this server through the
[WebSocket API datasource](https://grafana.com/grafana/plugins/golioth-websocket-datasource/).
They show no data until the server is enabled and the datasource is added, and
they work only in a Grafana that can reach the collector, so not Grafana Cloud.
Pick the WebSocket datasource and the device that reports rapid wind (your
Tempest or SKY) at the top of the dashboard. Live wind speed is shown in m/s,
as the station sends it. The external dashboard imports with only InfluxDB.

## Verify the image

A release builds the image once, pushes it by digest, scans that digest
for HIGH and CRITICAL issues, signs it and verifies the signature. Only then
do `latest` (from `main`) and the version tags (from `v*` tags) move to it,
so a failed or interrupted release never leaves a tag on an unchecked image.

Check a release yourself with cosign 3. Resolve the tag to a digest once,
verify that digest, and deploy that same digest, so a tag that moves in
between can't swap the image. The verify accepts only signatures made by this
repo's release workflow on `main` or a version tag:

```sh
set -eu
IMAGE=ghcr.io/overcookedpanda/weatherflow-collector
DIGEST=$(docker buildx imagetools inspect "$IMAGE:latest" --format '{{ .Manifest.Digest }}')
cosign verify "$IMAGE@$DIGEST" \
  --certificate-identity-regexp '^https://github.com/overcookedpanda/weatherflow-collector/\.github/workflows/release\.yml@refs/(heads/main|tags/v.+)$' \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com > /dev/null
echo "Verified: $IMAGE@$DIGEST"
```

`set -eu` stops at the first failed command, so the reference is printed only
after the verify succeeds. Use the printed `image@sha256:...` reference as the image
in your compose file. If nothing is printed, don't deploy.

## Development

Building the image yourself needs a free Docker Hub account and
`docker login dhi.io`, because the base images come from Docker Hardened
Images. The published image on GHCR needs no login.

```sh
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
ruff check . && pytest -q
```

See [CONTRIBUTING.md](CONTRIBUTING.md). Never commit tokens, station or
device IDs, coordinates or hostnames; CI and the pre-commit hooks scan for
secrets.

## License

[AGPL-3.0](LICENSE), as the original.
