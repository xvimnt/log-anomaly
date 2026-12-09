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
config/settings.yaml              Sumo endpoint, 6-month window, query list
queries/*.sumo                    production extraction queries (per host, 5 min)
queries/manual/*.sumo             same without host, sized for manual weekly exports
src/log_anomaly/sumo.py           Search Job API client
src/log_anomaly/extract.py        incremental download -> data/raw/<query>/<day>.parquet
src/log_anomaly/import_manual.py  manual UI exports -> data/raw/
src/log_anomaly/data.py           long format, app grouping, calendar features
src/log_anomaly/model.py          quantile model + anomaly rules
src/log_anomaly/incidents.py      incidents, alert grouping, Teams Adaptive Card
src/log_anomaly/evaluate.py       simulated failures, detection rate
src/log_anomaly/score.py          score any export with a trained model (+ HTML report)
src/log_anomaly/demo.py, report.py  demo pipeline and HTML reports
data/sample/                      October sample used by the demo
data/experiment/                  exports for experiments (e.g. fault injection)
models/, reports/                 trained models and generated reports (not in git)
exploration/                      first prototypes (one day of data)
tests/                            offline tests
CASE_STUDY.md                     what we did and why we chose this model
```

## Commands

All commands run from the project folder (`cd ~/log-anomaly`).

### Setup (once)

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/pip install -e .
cp .env.example .env        # fill in SUMO_ACCESS_ID, SUMO_ACCESS_KEY, TEAMS_WEBHOOK_URL
```

### 1. Download data from Sumo (needs the API key)

`log_anomaly.extract` runs the queries in `config/settings.yaml` one day at a time and saves
`data/raw/<query>/<day>.parquet`. It only downloads days that are missing, so it can be stopped and resumed.

```bash
.venv/bin/python -m log_anomaly.extract --dry-run                          # show what would be downloaded, no Sumo calls
.venv/bin/python -m log_anomaly.extract --days 1                           # yesterday only (good first test)
.venv/bin/python -m log_anomaly.extract                                    # last 180 days (6 months)
.venv/bin/python -m log_anomaly.extract --days 30                          # last 30 days
.venv/bin/python -m log_anomaly.extract --start 2026-06-01 --end 2026-06-30
.venv/bin/python -m log_anomaly.extract --only http_counts --only ci_levels   # some queries only
.venv/bin/python -m log_anomaly.extract --days 7 --force                   # re-download days that already exist
```

| Flag | Meaning |
|---|---|
| `--days N` | last N days up to yesterday (default: `lookback_days` = 180) |
| `--start`, `--end` | explicit date range (YYYY-MM-DD) |
| `--only NAME` | query name from `config/settings.yaml`; repeatable |
| `--force` | download again even if the day exists |
| `--dry-run` | list the jobs without calling Sumo |

### 2. Import manual exports (until the API key arrives)

```bash
.venv/bin/python -m log_anomaly.import_manual
```
Reads the CSVs in `data/manual/<query>/`, rejects files that hit the 100k export limit, converts to UTC,
reports missing time ranges and writes `data/raw/<query>/<day>.parquet`. See *Manual export* below.

### 3. Score an export and get a report

Scores any Aggregates-tab export of the per-host queries (`queries/*.sumo`) with a trained model.

```bash
.venv/bin/python -m log_anomaly.score --http-counts data/experiment/my_export.csv                 # print alerts
.venv/bin/python -m log_anomaly.score --http-counts data/experiment/my_export.csv --report        # + reports/report_my_export.html
.venv/bin/python -m log_anomaly.score --http-counts data/experiment/my_export.csv --report reports/today.html
.venv/bin/python -m log_anomaly.score --http-counts data/experiment/my_export.csv --project mmint  # one project only
.venv/bin/python -m log_anomaly.score --http-counts a.csv --http-latency b.csv --ci-levels c.csv --report
```

| Flag | Meaning |
|---|---|
| `--http-counts`, `--http-latency`, `--ci-levels` | export files (at least one) |
| `--report [PATH]` | write an HTML report (default `reports/report_<file>.html`) |
| `--project NAME` | only analyze this project |
| `--model PATH` | model to use (default `models/demo/model.joblib`) |
| `--keep-last` | also score the last 5-min slice (excluded by default: it is incomplete when the export runs mid-slice) |

Always writes `reports/score_alerts.csv`.

### 4. Demo (train + measure + report)

```bash
.venv/bin/python -m log_anomaly.demo                    # -> reports/demo.html, reports/teams_card.json, reports/alerts.csv
.venv/bin/python -m log_anomaly.demo --test-days 5      # hold out the last 5 days instead of 7
.venv/bin/python -m log_anomaly.demo --send-teams       # also post the alert card to TEAMS_WEBHOOK_URL
```
Trains on the October sample in `data/sample/`, scores the last week, plants 200 simulated failures to
measure detection, and saves the model to `models/demo/model.joblib` (used by `score`).

### 5. Tests

```bash
.venv/bin/python tests/test_sumo.py              # Sumo API client against mocked responses
.venv/bin/python tests/test_import_manual.py     # manual-export importer (overlap, DST change, gaps, truncated file)
```

### Exploration scripts (first prototypes, one day of data)

```bash
.venv/bin/python -I exploration/prototype.py <mmint_http_aggregates.csv> [output_dir]
.venv/bin/python -I exploration/detect.py --apache apache.csv --nginx nginx.csv --nginx nginx_no_time.csv --ci ci.csv [--out output_all]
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

## Demo results

Run with `.venv/bin/python -m log_anomaly.demo` (see *Commands*).

Uses the October sample in `data/sample/` (UI exports, ~6% of rows kept at random by the 100k cap):
trains on Oct 1–24, scores Oct 25–31, and plants 200 simulated failures in the test week to measure detection.

| Result (sample data) | |
|---|---|
| Simulated failures caught | 83% (5xx 98%, traffic drop 84%, latency 82%, ERROR lines 68%) |
| Teams alerts | ~3.4 per day (high severity, repeats within 2 h grouped) |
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
