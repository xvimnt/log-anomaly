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

All queries use `timeslice 5m` and exclude health checks (ELB, Route53, KEMP, Datadog).
Before the first download, **run each query in the Sumo UI for 1 hour** and check the Aggregates tab.

**Monitor queries** (run every 15 min; see *Commands → Monitor*). `http_counts.sumo` is also used, for the traffic model:

| File | Output | Projects |
|---|---|---|
| `deploy_builds.sumo` | build ids in code paths per host, first/last seen (a new id = a deploy) | apps with `live-N` / `build-portal-N` paths: integration-api, integration-py, rabbitmq, portal, accessportal, ... |
| `host_starts.sumo` | first/last 15-min slice with activity per host (a new host group = a deploy) | blue/green apps with `-BuildN` host names: alertmessage-api, alertmessage-cti, ... |
| `app_restarts.sumo` | start-up lines per host (all hosts restarting all their workers together = a deploy; a single worker recycled is not) | apps without a build id: mmint (integration-mm-fa) |
| `ci_errors.sumo` | ERROR lines by signature (message + PHP line), 15-min slices | PHP/CodeIgniter apps |
| `app_errors.sumo` | error lines by signature (log file + code file + message + line), 15-min slices. Level from the line itself (Sumo's `_loglevel` mislabels WARNING lines and traceback frames); also lowercase levels (`[error]`, JSON `"level": "error"`), uncaught exceptions (`ValueError: …`, one message per traceback line as in rabbitmq) and app programs (python, gunicorn…) writing to `daemon.log` | every other app log: integration-py, rabbitmq, mmint, notify, cometd-listener, stella-cai, windows apps, … (new projects automatically) |
| `http_errors.sumo` | HTTP 5xx responses by signature (site + status + method + path), 15-min slices | every Apache/Nginx site; catches broken endpoints of apps whose error log is not in Sumo (duchamp in dev only ships its access log) |
| `log_sources.sumo` | diagnostic: application log files per project and how many lines look like errors | run it when a project's errors are not detected: a project or file missing here does not reach Sumo |

**Environments.** `queries/*.sumo` are the source of truth and use `{{env}}` (default `prod`).
`queries/qa/` and `queries/dev/` are generated copies, ready to paste in the Sumo UI:
```bash
.venv/bin/python -m log_anomaly.query --write                  # regenerate queries/qa/ and queries/dev/
.venv/bin/python -m log_anomaly.query app_errors --env qa      # print one query (--list shows all)
```
Edit only `queries/*.sumo`, then run `--write`. The source-category prefix of each environment is set in
`config/settings.yaml` (`monitor.environments`); check that the qa/dev prefixes match Sumo before using them.

## Structure

```
config/settings.yaml              Sumo endpoint, training queries, monitor settings (every 15 min, environments, queries)
queries/*.sumo                    extraction queries ({{env}} placeholder, prod by default)
queries/qa/, queries/dev/         generated copies for qa and dev (do not edit)
src/log_anomaly/sumo.py           Search Job API client
src/log_anomaly/extract.py        incremental download -> data/raw/<query>/<day>.parquet
src/log_anomaly/train.py          train the traffic model on exports of the queries (one model per environment)
src/log_anomaly/data.py           long format, app grouping, calendar features
src/log_anomaly/model.py          quantile model + anomaly rules
src/log_anomaly/incidents.py      incidents, alert grouping, Teams Adaptive Card
src/log_anomaly/evaluate.py       simulated failures, detection rate
src/log_anomaly/score.py          score any export with a trained model (+ HTML report)
src/log_anomaly/deploys.py        detect deploys from the logs (build ids, new host groups, app restarts)
src/log_anomaly/deploy_check.py   compare errors before/after each deploy (new, increased, gone)
src/log_anomaly/monitor.py        every-15-min run: deploys + errors + traffic model -> HTML report and Teams
src/log_anomaly/query.py          print/generate queries per environment
src/log_anomaly/run_query.py      run any query through the Sumo API and save the CSV (exploration)
frontend/server.py, static/        live web page: checks the selected environment every minute (Sumo API)
src/log_anomaly/demo.py, report.py  demo pipeline and HTML reports of the traffic model (demo, score)
src/log_anomaly/payload.py        monitor result as JSON for the web page (which draws its own charts)
data/sample/                      October sample used by the demo
data/experiment/                  exports for experiments (e.g. fault injection)
models/, reports/                 trained models and generated reports (not in git)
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

### 2. Train a model for an environment (manual exports until the API key arrives)

```bash
.venv/bin/python -m log_anomaly.query http_counts --env dev     # paste in Sumo, Aggregates tab, Export CSV
.venv/bin/python -m log_anomaly.train --env dev                 # reads data/train/dev/ -> models/dev/model.joblib
```
Save the exports in `data/train/<env>/` named after the query: `http_counts*.csv` (and optionally
`http_latency*.csv`, `ci_levels*.csv`). Export in parts that stay under 100k rows (one week or a few days each);
overlaps between files are dropped. Needs 7+ days, ideally 3–4 weeks. One model per environment, because dev, qa
and prod traffic is very different. `models/demo/model.joblib` is the prod model trained by the demo.

### 3. Score an export and get a report

Scores any Aggregates-tab export of the queries in `queries/` with a model trained on the same environment
(`--model models/dev/model.joblib` for dev; the default is the prod demo model).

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

### Web page (live)

```bash
.venv/bin/python frontend/server.py        # open http://localhost:8765
```
Needs `SUMO_ACCESS_ID` / `SUMO_ACCESS_KEY` in `.env`. Live monitoring of the selected environment (prod, qa, dev):
while the page is open, the server checks it every `live.every_seconds` (60 s by default, `config/settings.yaml`) and
the page redraws by itself. Errors per minute for the last hour (stacked by project, last ~3 minutes marked as still
arriving because logs reach Sumo a few minutes late), deploys and new errors on top, then the timeline, new errors
outside deploys and abnormal traffic of the last hour.

Switching environment shows a loading state and keeps the current one on screen until the new one is ready. The first
check of an environment downloads 8 days of history (a few minutes); then each check takes ~10-20 s.

The Sumo API key is shared with the team, so the page is light on it: only the environment selected in an open page
is checked (others stop 30 s after no page asks for them), one search at a time, 3 error searches per check (run per
minute; their 15-min rows are built from the same results) and the deploy searches every 5 min: about 15-20 API calls
a minute, ~6-8% of the key's 4 requests/second. After a failure (e.g. rate limit) the next check waits 2x, 4x... up
to 10 min. Several pages on the same environment share one check. Bookmarkable: `http://localhost:8765/?env=qa`.

**Reports of a date range.** Pick *from* / *to* (New York time, up to 7 days) under the environment and click
**Generate report**: a new tab shows the same page for that range (errors per 15 min or per hour, timeline, errors with
the **New deploy** badge, traffic). **Download HTML ↓** saves it as one file that opens without the server, to share.
Errors are compared with the 7 days before, so a report needs [start - 7 days, end + 1 h]:
- inside what the live view already keeps (`data/live/<env>/`, ~8 days): no Sumo search, ~40 s per day of range;
- older: downloaded once into `data/reports/<env>/` (one search per query and day, one at a time: ~5 min for a
  one-day report) and reused by later reports. One report is generated at a time.

Same from the command line: `python -m log_anomaly.range_report --env prod --start 2026-12-10T00:00 --end 2026-12-11T00:00 --out r.json`.

Runs locally with the standard library only.

### 4. Monitor (the every-15-min run)

One command does everything: detects deploys, checks the hour after each one, finds new errors outside deploys,
runs the traffic model (prod only), prints what it found and posts to Teams. To see it as a report, use the web
page (live, or a date range).

Manual mode (exports from the Sumo UI, see the table in step 5 below; add `http_counts*.csv` for traffic):
```bash
.venv/bin/python -m log_anomaly.monitor --env prod --data data/experiment
.venv/bin/python -m log_anomaly.monitor --env dev --data data/dev
```
Run the queries in Sumo for **"Last 2 days"** (`monitor.export_days`). The range each export covers is taken from
when the file was saved (copy files with `cp -p` / `mv` so that time is kept); `--since` / `--until` override it.
Live mode (needs the Sumo Access Key; to schedule every 15 min with cron / EventBridge):
```bash
.venv/bin/python -m log_anomaly.monitor --env prod --fetch --send-teams
```
`--fetch` downloads only what is new for each query into `data/live/<env>/` (keeps `monitor.history_days` = 8 days)
and reports new errors since the previous run, so each run is quick (under a minute). `--lookback N` reports the last
N hours of data instead: `0.25` = the last complete 15-min slice, `1` = the last hour, `24` = the last day. Each run also
downloads the slice in progress (and the one that just ended, since logs reach Sumo a few minutes late), so the
15-minute report includes errors from a minute ago; its counts fill in on the next runs. The window takes whole
15-min slices (at 12:01 "last 15 minutes" = 11:45–12:01); everything before it is only the baseline (7 days).
```bash
.venv/bin/python -m log_anomaly.monitor --env prod --fetch --lookback 0.25   # last 15 minutes
.venv/bin/python -m log_anomaly.monitor --env prod --fetch --lookback 1      # last hour
``` `--send-teams` posts each problem once (remembered in
`data/live/<env>/sent.json`).

Deploy verdicts (the web page shows deploys with problems under Errors with a **New deploy** badge, the others folded):

| Verdict | Meaning |
|---|---|
| ✖ Problems | new or increased errors after the deploy, or abnormal traffic in that hour |
| ✔ OK | nothing new |
| ◷ In progress | deploy less than 1 hour ago: judged on the minutes so far, checked again in the next run |
| – No data | less than 24 h of history before it, or no data after it |

Limits: `--fetch` is not tested against the real API yet. Errors outside deploys are noisy with less than 7 days of
history. The traffic model was trained on prod (October sample) and is only used in prod.

### 5. Post-deploy check, step by step (manual exports)

Replaces the manual review the team does in Sumo after every deploy: for each deploy, the hour after it is
compared with the previous 7 days of the same project. Errors that already existed at the same level are ignored.

1. Export from the Sumo UI (Aggregates tab → Export CSV) into `data/experiment/`:

   | Query | Range | File |
   |---|---|---|
   | `queries/deploy_builds.sumo` | 7–30 days | `deploy_builds.csv` |
   | `queries/host_starts.sumo` | same | `host_starts.csv` |
   | `queries/app_restarts.sumo` | same | `app_restarts.csv` |
   | `queries/ci_errors.sumo` | 7 days (split into 2–3 day parts if it hits 100k rows) | `ci_errors.csv` (or `ci_errors_1.csv`, ...) |
   | `queries/app_errors.sumo` | same | `app_errors.csv` (or `app_errors_1.csv`, ...) |

   Use **Manual** parse mode in Sumo (not Auto Parse); the queries do their own parsing and run faster.
   These queries use `{{env}}` for the environment. Print one ready to paste with
   `.venv/bin/python -m log_anomaly.query app_errors --env prod` (or `--env dev`; `--list` shows all).

2. Detect the deploys:
   ```bash
   .venv/bin/python -m log_anomaly.deploys --builds data/experiment/deploy_builds.csv \
       --hosts data/experiment/host_starts.csv --restarts data/experiment/app_restarts.csv
   # -> data/experiment/deploys_detected.csv (time, project, apps, builds, signal); each input is optional
   ```

3. Check each deploy:
   ```bash
   .venv/bin/python -m log_anomaly.deploy_check --deploys data/experiment/deploys_detected.csv \
       --errors data/experiment          # reads every *_errors*.csv there (PHP and Python together)
   # -> one message per deploy + reports/deploy_check.csv + reports/deploy_check_teams.json (Teams cards)
   ```
   Check any moment instead of the detected deploys (manual test, error outside a deploy):
   ```bash
   .venv/bin/python -m log_anomaly.deploy_check --at "2026-12-09 07:40" --project mmint --window 15 --errors data/experiment
   ```
   `--window N` judges the N minutes after the deploy instead of 60 (the export must cover them).

   Find **when** new errors started, without a deploy (default window 15 min):
   ```bash
   .venv/bin/python -m log_anomaly.deploy_check --scan --errors data/dev
   ```
   The range each export covers is taken from when the file was saved (see *Monitor*); `--since` / `--until`
   override it.
   Tested in dev (Dec 9): an error introduced by hand in mmint (`Error creating site`, 7 times) was found at 07:45.
   In prod the scan is still noisy (~25 moments/day on 2-day exports); it needs 7+ days of history.

   Add `--send-teams` to post the failed deploys to `TEAMS_WEBHOOK_URL` (from `.env`), and `--teams-all` to also
   post the OK ones.

| Result | Meaning |
|---|---|
| ✅ | no new errors and no increases in the hour after the deploy |
| ❌ `NEW` | a signature not seen (or seen less than once every 5 windows) in the previous 7 days, ≥ 5 times |
| ❌ `UP` | a known signature ≥ 4× its usual hourly count and +30 |
| `GONE` | a frequent error that stopped after the deploy (likely fixed) |
| ⏭️ | less than 24 h of error history before the deploy, or the export ends too soon after it |

Deploy detection was checked against Bitbucket merges (Nov 10 – Dec 8): alertmessage-api 11 of 11 deploys and
integration-api 23 of 24 follow a merge to `master` (alertmessage-api within 15 min); mmint matches the merges to `main`,
including two reverts (Nov 16, Dec 2).

Messages every deploy produces by itself (gunicorn `Worker ... was sent SIGTERM`) are ignored: list `IGNORE` in
`deploy_check.py`.

Caught on past data: integration-py `live-576` (Nov 17 14:42, after LSSF-1049 / PR #1054): `int-py can't start: Vault
setting problem(s)` ~17k times on 5 hosts for 30 min.

Limitations: a project's deploys are only detected if one of the three signals applies to it. Apps that log few
errors (mmint) need the HTTP 5xx/latency signal too: the reverted mmint deploy of Nov 16 left no error lines. A restart without a code change (`app_restarts`) is also reported as
a deploy; checking errors after it is still useful.

### 6. Demo (train + measure + report)

```bash
.venv/bin/python -m log_anomaly.demo                    # -> reports/demo.html, reports/teams_card.json, reports/alerts.csv
.venv/bin/python -m log_anomaly.demo --test-days 5      # hold out the last 5 days instead of 7
.venv/bin/python -m log_anomaly.demo --send-teams       # also post the alert card to TEAMS_WEBHOOK_URL
```
Trains on the October sample in `data/sample/`, scores the last week, plants 200 simulated failures to
measure detection, and saves the model to `models/demo/model.joblib` (used by `score`).

### 7. Tests

```bash
.venv/bin/python tests/test_sumo.py              # Sumo API client against mocked responses
.venv/bin/python tests/test_deploy_check.py      # deploy detection (3 signals) and before/after error comparison
```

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
| Post-deploy check: deploy detection + before/after error comparison | ✅ prototype on manual exports (PHP); Python query pending real test |
| Post-deploy check: deploys of blue/green apps (alertmessage-api) and mmint | ✅ validated against Bitbucket merges |
| Post-deploy check: Teams card per deploy | ✅ (`--send-teams`) |
| Monitor (`monitor.py`): deploys + errors + traffic model, HTML report, Teams | ✅ on manual exports (prod and dev) |
| Queries for qa and dev | ✅ generated; prefixes to confirm in Sumo |
| Monitor every 15 min with `--fetch` | ⏳ (needs the Sumo Access Key) |

## Model (plan)

1. **Per-series forecasting (gradient-boosted quantile regression; scikit-learn now, LightGBM optional)**: one series per project/host-group and metric
   (requests, 4xx/5xx rate, ERROR rate, p95 latency). Features: hour of day, day of week, recent values.
   Predicts the normal range (p01-p99); outside the range = anomaly.
2. **Per-project Isolation Forest**: unusual combinations of metrics even when each looks normal on its own.
3. **Fallback rules**: silent host, 5xx spikes, daily health (first prototype in git history).
4. **Later**: using Teams feedback, a supervised model that learns which alerts are worth sending.

## Production (plan, AWS)

- **Monitor**: ECS task every 15 min (EventBridge) running `monitor --fetch --send-teams` per environment.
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
