# log-anomaly

Machine learning model that detects anomalies in production logs (Sumo Logic)
across all projects and sends alerts to Microsoft Teams.

## How it works

```
Sumo Logic ──(Search Job API)──> 5-min aggregated data ──> model ──> anomaly? ──> Teams
     │                                                                 ▲
     └── 6 months of history ──> monthly retraining ───────────────────┘
```

- **No raw logs are downloaded.** Sumo aggregates every 5 min (counts, errors, latency) and only those aggregates are downloaded.
- **One query per log type, not per project.** New projects are included automatically.
- **Monthly retraining** using the last 6 months, because projects and their logs evolve.
  Downloads are incremental: each month only fetches the new month.
- **Application logs only.** OS logs are excluded (varlogs, Windows event/security logs, hostmetrics).

## Queries (`queries/`)

| File | Output | Projects |
|---|---|---|
| `http_counts.sumo` | requests, 4xx, 5xx per project/host | all projects with Apache or Nginx (~19) |
| `http_latency.sumo` | p50/p95/p99/max latency in ms | those that log response time |
| `ci_levels.sumo` | lines per level (ERROR/WARNING/NOTICE) | PHP/CodeIgniter apps (~9) |
| `app_loglevel.sumo` | lines per `_loglevel` | rabbitmq, integration-py, mmint, stella-cai, notify, ... |
| `source_volume.sumo` | lines per source/host | all (detects services that stop logging) |

All queries use `timeslice 5m` and exclude health checks (ELB, Route53, KEMP, Datadog).
Before the first download, **run each query in the Sumo UI for 1 hour** and check the Aggregates tab.

## Structure

```
config/settings.yaml        Sumo endpoint, 6-month window, query list
queries/*.sumo              extraction queries
src/log_anomaly/sumo.py     Search Job API client
src/log_anomaly/extract.py  incremental download -> data/raw/<query>/<day>.parquet
exploration/                prototypes with Nov 25, 2026 data (statistical rules)
tests/                      offline tests
```

## Usage

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt && .venv/bin/pip install -e .
cp .env.example .env      # set SUMO_ACCESS_ID and SUMO_ACCESS_KEY

.venv/bin/python -m log_anomaly.extract --dry-run          # preview what will be downloaded
.venv/bin/python -m log_anomaly.extract --days 1           # test with 1 day
.venv/bin/python -m log_anomaly.extract                    # 6 months (900 jobs, can be stopped and resumed)
```

## Manual export (until the API key arrives)

The Sumo UI caps exports at 100,000 rows, so the full queries (per host) don't fit.
`queries/manual/` has the same queries **without `_sourcehost`**, sized so **one week** fits:

| Query | Rows/week | Folder |
|---|---|---|
| `manual/http_counts_project.sumo` | ~38k | `data/manual/http_counts_project/` |
| `manual/http_latency_project.sumo` | ~26k | `data/manual/http_latency_project/` |
| `manual/ci_levels_project.sumo` | ~62k | `data/manual/ci_levels_project/` |

1. Run each query for one week (Aggregates tab -> Export CSV). Overlapping weeks are fine.
2. Save the CSV in its folder (any file name).
3. `.venv/bin/python -m log_anomaly.import_manual` -> rejects truncated files, converts to UTC,
   reports missing time ranges, writes `data/raw/<query>/<day>.parquet`.

`app_loglevel` and `source_volume` are too big even per week (~290k rows) and need the API.

## Demo

```bash
.venv/bin/python -m log_anomaly.demo                # -> reports/demo.html, reports/teams_card.json, reports/alerts.csv
.venv/bin/python -m log_anomaly.demo --send-teams   # also posts the card to TEAMS_WEBHOOK_URL
```

Uses the October sample in `data/sample/` (UI exports, ~6% of rows kept at random by the 100k cap):
trains on Oct 1–24, scores Oct 25–31, and plants 200 simulated failures in the test week to measure detection.

| Result (sample data) | |
|---|---|
| Simulated failures caught | 83% (5xx 98%, traffic drop 84%, latency 82%, ERROR lines 68%) |
| Teams alerts | ~3 per day (high severity, repeats within 2 h grouped) |
| Training time | ~10 s |

Most misses are windows where the sample has only 1–2 data points; complete data from the API should do better.

Code: `data.py` (long format + calendar features), `model.py` (quantile model + rules), `incidents.py`
(incidents, alert grouping, Teams card), `evaluate.py` (simulated failures), `report.py`, `demo.py`.

## Status

| Step | Status |
|---|---|
| Exploration and queries | ✅ |
| Sumo client + incremental download | ✅ (tested with mocked responses, pending real API test) |
| Model, alert grouping, Teams card, demo report | ✅ (on sample data) |
| Request Sumo Access Key | ⏳ pending |
| Download 6 months (complete, per host) | ⏳ |
| Validate against real incidents (JIRA) | ⏳ |
| 5-min scoring in AWS + Teams alert | ⏳ |
| "Useful / false alarm" feedback from Teams | ⏳ |

## Model (plan)

1. **Per-series forecasting (gradient-boosted quantile regression; scikit-learn now, LightGBM optional)**: one series per project/host-group and metric
   (requests, 4xx/5xx rate, ERROR rate, p95 latency). Features: hour of day, day of week, recent values.
   Predicts the normal range (p01-p99); outside the range = anomaly.
2. **Per-project Isolation Forest**: unusual combinations of metrics even when each looks normal on its own.
3. **Fallback rules** (from `exploration/detect.py`): silent host, 5xx spikes, daily health.
4. **Later**: using Teams feedback, a supervised model that learns which alerts are worth sending.

## Production (plan, AWS)

- **Scoring**: Lambda or ECS task every 5 min (EventBridge). Queries Sumo for the last 30 min, scores, and alerts.
- **Training**: monthly ECS task (EventBridge). Downloads the new month, trains, and saves models to S3.
- **Data and models**: S3. **Credentials**: Secrets Manager.
- **Teams**: Workflows webhook ("Post to a channel when a webhook request is received").
  Office 365 "Incoming Webhook" connectors are being retired by Microsoft.

## Notes

- **Sumo cost**: scanning 6 months of logs may consume plan credits. Confirm with the Sumo administrator
  before running the full download (you can start with `--days 30`).
- **Access Key**: created by an admin in Administration > Security > Access Keys. Needs permission to run searches.
  The endpoint depends on the deployment (`service.us2.sumologic.com` -> `api.us2.sumologic.com`); adjust in `config/settings.yaml`.
- For hostnames with a number or build suffix (`AppDev-SEEMYPortal-Build82-3`), hosts are grouped by application
  by stripping that suffix; hosts are only compared within the same app.
