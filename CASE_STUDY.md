# Case study: ML anomaly detection for production logs

**Goal:** a machine learning model that watches the production logs of all our projects, detects when something
is behaving abnormally, and notifies the right people in Microsoft Teams.

**Status (Nov 27, 2026):** working demo trained on sample data. Production rollout is waiting on a Sumo Logic API key.

This document explains what we did, what we found along the way, and **why we chose this design over the
alternatives**, so anyone joining the project can understand and challenge the decisions.

---

## 1. Summary

| | |
|---|---|
| Data source | Sumo Logic, ~29 projects, >100M log lines/day |
| What the model sees | 5-minute aggregates per project/app/host: requests, 4xx/5xx rates, latency p95, ERROR lines |
| Model | Gradient-boosted **quantile regression**: learns the normal range of every metric by time of day and day of week |
| Detection rule | Far outside the normal range, or several moderate excursions within 20 minutes |
| Demo result | **83% of 200 simulated failures caught** in a week the model never saw, **~3 Teams alerts/day** |
| Training cost | ~10 seconds on a laptop, no GPU; retrained monthly on the last 6 months |

---

## 2. Constraints that shaped the design

1. **Logs are massive.** One project (mmint) produces 100,000 lines in ~16 minutes. Moving raw logs out of Sumo is not practical.
2. **Projects are heterogeneous.** Apache, Nginx, PHP (CodeIgniter), Python, Windows apps, RabbitMQ… each with its own format.
   We have 20+ projects and cannot hand-build one model per project.
3. **Projects change.** New builds rename hosts, new projects appear, log formats evolve. The model must be retrained regularly
   (decision: **monthly, on the last 6 months**).
4. **No labeled incidents.** We have no clean history of "this 5-minute window was an incident", so we cannot start with a
   supervised classifier.
5. **People must trust the alerts.** An alert has to say *what* is abnormal and *compared to what*, or it will be ignored.
6. **Infrastructure:** AWS for compute, Microsoft Teams for notifications.

---

## 3. How we got here (the journey)

### 3.1 First look at raw logs
We started with a raw export of mmint logs (100,000 rows). Findings:
- It covered only **~16 minutes**: the Sumo UI caps exports at 100,000 rows.
- ~17% of lines were health checks (`GET /`). Noise to filter.
- Every request carries a request ID, and the lines collapse into ~1,400 message "templates".

**Decision:** don't export raw logs. Let Sumo aggregate every 5 minutes and export only the aggregates.

### 3.2 First prototype on one project (mmint, Nov 25)
An HTTP aggregation query (requests, errors, latency per endpoint and host per minute) covered the full day in ~70k rows.
A prototype with rolling statistics and Isolation Forest (`exploration/prototype.py`) found plausible events
(a 3 s latency spike on `/v1/site/lookup`, recurring 4xx bursts on `/v1/Zone`, a 12x traffic jump at 10:00).
Lesson: the 100k cap applies to the **Messages** tab. Aggregates must be exported from the **Aggregates** tab.

### 3.3 Inventory of all projects
A count by source category showed **29 projects** and ~117M lines. Two key observations:
- Sumo's automatic `_loglevel` is empty for >85% of lines in most projects, so "count ERRORs" does not work everywhere.
- Logs repeat by **type**, not by project: `apachelogs` in 10 projects, `nginxlogs` in 9, `cilogs` (PHP) in 9, `varlogs` (OS) in 19.

**Decision: one query per log type, not per project.** Apache and Nginx access logs have a standard format with status code
(and usually response time), so 2 queries cover ~19 projects. New projects are included automatically.

**Decision: application logs only.** The team does not use OS logs (varlogs, Windows event/security logs, host metrics),
so they are excluded.

### 3.4 One day across all projects (Nov 25)
A generic detector across 19 projects surfaced:
- A cluster between **06:00 and 07:50** where accessportal, portal and warehouse-ci all slowed down at once (a shared dependency?).
- `integration-api` (Internal-INT hosts) at **8–13 s** latency twice (normal ~0.8 s).
- **Chronic problems** the trend detector cannot see because they are "normal" all day: alertmessage-alarm with 79% ERROR lines,
  alertmessage-alarm-fa at 3.7% 5xx, Location-API at 99.9% 4xx.
- A side finding for the security team: a probe for a known PHP framework exploit got an HTTP 200 on alertmessage-api.

Things we fixed along the way:
| Problem | Cause | Fix |
|---|---|---|
| 5 Nginx projects missing from results | They don't log response time; the percentile aggregation dropped their rows | Separate queries for **counts** and **latency** |
| 184 "host is worse than its peers" alerts, mostly in `portal` | `portal` is really 3 apps (AFF, LS, SEEMY) on different hosts | Group hosts by app (strip node/build suffix) → 57 alerts; require 2+ consecutive slices → 1 |
| Health checks dominating some projects | ELB, Route53, KEMP, Datadog probes | Filtered in every query |

### 3.5 A month of data
A one-month export again hit exactly 100,000 rows. We checked whether the truncated data was still usable:
- Rows per hour were uniform and row order had no relation to values (correlation 0.003): **Sumo dropped rows at random**.
- Per-host values matched the complete Nov 25 data (integration-api median 2,661 vs 2,684 requests/5 min).

**Decision:** use it for the demo (~6% of October's rows), and get complete data through the Search Job API for production.
We did not mix in the Nov 25 files because they came from older queries with different health-check filters.

---

## 4. The model: options considered and why we chose this one

### 4.1 What the model needs to do
For each project/app/metric and each 5-minute slice, answer: **"is this value normal for this service, at this time of day,
on this day of the week?"** and explain the answer ("latency 4.1 s, normal for this time is 245 ms").

### 4.2 Options

| Approach | Pros | Why not (as the main model) |
|---|---|---|
| **Fixed thresholds** (e.g. 5xx > 5%) | Simple | One threshold can't fit 19 projects; traffic at 3 am vs 9 am differs 10x+. Endless tuning. |
| **Rolling statistics** (compare to last 1–2 h, robust z-score) | No training, used in our first prototype | No memory of weekly patterns: every morning ramp looks like an anomaly, and a problem that lasts 2 h becomes "normal". |
| **Isolation Forest** (multivariate outliers) | Unsupervised, catches unusual combinations | Tried it in the prototype: it says *that* a minute is odd but not *which metric* or *what was expected*, so alerts are hard to act on. Kept as a candidate secondary detector. |
| **One forecasting model per series** (Prophet, ARIMA) | Good seasonality | Hundreds of separate models to train, store and monitor; every new project or renamed host needs a new one. |
| **Deep learning on log sequences** (LSTM / DeepLog) | Can catch unusual event sequences | Needs raw logs (which we decided not to move), long history, labeled-ish data and GPUs. Too heavy for the value at this stage. |
| **Log template mining** (Drain3) | Detects new/rare messages, format-agnostic | Needs raw log lines. Deferred until we have a pipeline that can stream them (e.g. Sumo → S3). |
| **Supervised classifier** | Learns what people care about | Needs labeled incidents, which we don't have yet. Planned as phase 2, fed by Teams feedback. |
| ✅ **Global gradient-boosted quantile regression** | One model for all projects, learns daily/weekly patterns, gives an expected value and range, trains in seconds | Chosen. See below. |

### 4.3 Why quantile regression
Instead of predicting one number, the model predicts three: the **5th percentile, the median and the 95th percentile** of what
is normal. That gives us:
- **A normal range, not just a forecast.** Some services are naturally noisy and some are steady. The range width captures that,
  so a jump is judged relative to how much that service usually varies.
- **Explainable alerts.** Every alert says "rose to X, normal for this time is Y (range A–B)". People can verify that in seconds.
- **Daily and weekly patterns.** Features are time of day and day of week (local time, so daylight saving changes don't create
  fake anomalies). Example of what it learned for one mmint host: Tuesday 9 am ≈ 780 requests/5 min, Sunday 9 am ≈ 160.

### 4.4 Why one global model
The series (project | app | log source | metric) is a **categorical feature** of a single model per metric, instead of one model
per series:
- **15 models total** (5 metrics × 3 quantiles) cover 102 series across 19 projects.
- **New projects and renamed hosts** are handled at the next monthly retrain, with no code changes.
- Small or quiet services **borrow patterns** (e.g. "Sunday is quieter") from the others.
- Training takes **~10 seconds** on a laptop.

Library: scikit-learn `HistGradientBoostingRegressor` with quantile loss. LightGBM is equivalent and can be swapped in;
we used scikit-learn because LightGBM needed an extra system library on the dev machine.

### 4.5 Metrics
| Metric | Why | Direction |
|---|---|---|
| Traffic volume (requests/5 min) | Outages, stuck clients, floods | Up **and** down |
| 4xx error rate | Broken clients, scans, bad deploys | Up |
| 5xx error rate | Server failures | Up |
| Latency p95 | Slowness users feel | Up |
| ERROR log lines (PHP apps) | Application errors without HTTP impact | Up |

Rates are used instead of counts so traffic changes don't look like error spikes. Counts and latency are modeled in log space
because their changes are multiplicative (2x, 10x).

### 4.6 From prediction to alert
1. **Anomaly** if the value is ≥1.5 band-widths outside the normal range, **or** there are ≥3 moderate excursions within
   20 minutes (sustained problems are more trustworthy than one spike).
2. **Must be meaningful in real units** (e.g. latency +300 ms and 2.5x the typical value; 5xx +3 points), so tiny absolute
   changes on quiet services don't page anyone.
3. **Incidents:** anomalous slices of the same series less than 15 minutes apart are merged.
4. **Alerts:** repeats of the same series within 2 hours are folded into one alert with a burst count.
5. **Severity:** high → Teams immediately; medium → daily digest; low → report only.

### 4.7 Hosts and load balancing
Hosts of the same app are grouped (`AppDev-SEEMYPortal-Build82-3` → `AppDev-SEEMYPortal`), and only hosts of the same app are
compared. For traffic volume, the **node number** (the trailing `-3`) is a model feature: load balancers give nodes different
weights (e.g. 1:1:2:3), and node 3 stays node 3 across redeploys. This lifted traffic-drop detection from 16% to 84%.

---

## 5. How we measured it

We have no labeled incidents yet, so we **plant realistic failures** in the held-out test week and check how many the model flags:

| Simulated failure | Caught |
|---|---|
| 5xx errors +20 points | 98% (49/50) |
| Traffic drops to 10% | 84% (42/50) |
| Latency x6 | 82% (41/50) |
| ERROR lines x10 | 68% (34/50) |
| **Overall** | **83% (166/200)** |

Iterations that got us there:
| Change | Effect |
|---|---|
| Baseline quantile model | 74% overall |
| Sustained rule (≥3 excursions in 20 min) | latency 64% → 92% on that run; overall 86% |
| Node feature for traffic volume | traffic drops 16% → 84% |
| Judge "meaningful change" against the typical value, not the top of the range | latency 74% → 82% |

Most remaining misses are windows where the **sampled** data has only 1–2 points. With complete data from the API we expect
detection to improve.

**Alert volume** on the real test week (Oct 25–31): 98 anomalous bursts → 81 alerts → **20 high severity (~3 per day)**.

---

## 6. What it found in the real test week (to validate with the teams)
- **notify:** bursts of **90%+ 5xx errors** several times a day, all week.
- **accessportal:** latency **~4 s** (normal 245 ms) early Sunday morning. Maintenance or backup job?
- **integration-api:** latency 4.7 s on Sunday at 14:20.
- **portal:** 4xx/5xx spikes and a 10x traffic jump.

If these match known incidents, that's the strongest validation we can get today.

---

## 7. Limitations
- **Demo data is a ~6% random sample** of one month. Production needs complete data (API) and 6 months of history.
- **3 of 5 log types covered.** Log levels for non-HTTP apps (rabbitmq, integration-py, mmint…) and volume per source
  (Windows apps, receivers…) are too large to export by hand and need the API.
- **Rules on top of the model are hand-tuned** (thresholds, 20-minute window, severity). They should be re-tuned with
  real feedback.
- **Chronic problems** (a service that fails all day) are learned as normal by design. They are reported separately as
  "health of the day", not as anomalies.

---

## 8. Next steps
1. **Sumo API key** → download 6 months of complete, per-host data (`python -m log_anomaly.extract`).
2. **Retrain and re-measure** on full data; validate against real incidents from JIRA.
3. **Production on AWS:** scoring every 5 minutes (Lambda/ECS + EventBridge), monthly retraining job, models and data in S3,
   credentials in Secrets Manager.
4. **Teams:** Workflows webhook (Office 365 Incoming Webhooks are being retired), "Useful / False alarm" buttons.
5. **Phase 2:** supervised model trained on that feedback to rank which alerts matter; log template mining (Drain3) once raw
   logs can be streamed.

---

## 9. Where things are

| Path | What |
|---|---|
| `queries/*.sumo` | Production extraction queries (one per log type, per host, 5 min) |
| `queries/manual/` | Same queries without host, for manual weekly exports (removed Dec 9: one general query per log type, `log_anomaly.train` trains on its exports) |
| `src/log_anomaly/extract.py`, `sumo.py` | Incremental download through the Search Job API |
| `src/log_anomaly/data.py` | Long format, app grouping, calendar features |
| `src/log_anomaly/model.py` | Quantile model and anomaly rules |
| `src/log_anomaly/incidents.py` | Incidents, alert grouping, Teams Adaptive Card |
| `src/log_anomaly/evaluate.py` | Simulated failures and detection rate |
| `src/log_anomaly/demo.py`, `report.py` | Demo pipeline and HTML report (`reports/demo.html`) |
| `exploration/` | First prototypes (one day of data, rolling statistics, Isolation Forest); removed Dec 9, in git history |

Run the demo:
```bash
.venv/bin/python -m log_anomaly.demo
```
