# Runbook

What to do when an alert fires or a scheduled job fails. Commands assume the
compose deployment of `deploy/README.md`, run from the repository folder on the
server. Each alert in `deploy/monitoring/alerts.yml` links to its section here.

## Service levels

From `docs/PROJECT_SPEC.md` section 12, plus the availability and data targets
the alerts watch. A breach over the window is an alert; the error budget is what
the target leaves.

| Service level | Target | Window | Alert |
|---|---|---|---|
| API answers | 99.5 % of minutes up (about 3.6 hours down a month) | 30 days | [FinopsApiDown](#finopsapidown), page |
| Tool calls succeed | at most 5 % failed | 5 minutes | [FinopsToolFailureRateHigh](#finopstoolfailureratehigh), page |
| Simple questions | P95 at most 10 s | 15 minutes | [FinopsSimpleQuestionsSlow](#finopssimplequestionsslow) |
| Multi-step questions | P95 at most 30 s | 15 minutes | [FinopsMultiStepQuestionsSlow](#finopsmultistepquestionsslow) |
| Tasks complete | at least 95 % | 30 minutes | [FinopsTasksFailing](#finopstasksfailing) |
| Model replies pass their schema | at least 90 % | 10 minutes | [FinopsModelRepliesFailing](#finopsmodelrepliesfailing) |
| Model spend | about 5 US cents a request | 1 hour | [FinopsCostPerRequestHigh](#finopscostperrequesthigh) |
| Cost data | each closed month published by the deadline (25th) | daily | [FinopsCostDataLate](#finopscostdatalate) |
| Amounts | 100 % correct: a wrong amount blocks a release | each release | CI release gate |
| Backups | a restorable backup less than 26 hours old | weekly drill | [Restore drill failed](#restore-drill-failed) |

`page` alerts need someone now; `ticket` alerts can wait for working hours.

## First steps for any alert

```bash
docker compose ps
```

```bash
docker compose logs --since 30m api | tail -n 200
```

```bash
curl -s http://127.0.0.1:8000/readyz
```

Logs are JSON with a `request_id`; they never contain questions, answers,
amounts or tokens. `/readyz` lists each dependency (database, checkpoints,
memory, cost data, document index) and data freshness. To follow one request,
search the logs for its `X-Request-ID`, then its audit trail:

```bash
docker compose exec api python -c "import os,json; from finops_agent.persistence.store import Store, create_store_engine; print(json.dumps(Store(create_store_engine(os.environ['FINOPS_STORE_URL'])).audit_for('REQUEST_ID'), indent=1, default=str))"
```

## Alerts

### FinopsApiDown

Prometheus cannot scrape `/metrics`: the API is down or unreachable.

1. `docker compose ps api`: restarting in a loop? Read `docker compose logs api`.
2. Common causes:
   - **Postgres down**: `docker compose ps postgres`, `docker compose logs postgres`.
     A full disk stops Postgres: check `df -h` and the `pgdata` volume.
   - **Gold file missing** with `FINOPS_GOLD_SYNTHETIC=0`: the log says "No Gold
     data at ...". Restore it from the newest `gold-*.duckdb.gz` backup or load it
     again ([Real billing data](../deploy/README.md#real-billing-data)).
   - **A failed migration** after an upgrade: roll back to the previous image (see
     [Roll back a release](#roll-back-a-release)).
   - **The identity provider's keys cannot be fetched** at start: check
     `FINOPS_OIDC_ISSUER` and outbound network.
3. `docker compose up -d api` once the cause is fixed; `curl -s http://127.0.0.1:8000/readyz`.

Drafts waiting for review, paused follow-ups and memory are in Postgres, so a
restart loses nothing.

### FinopsToolFailureRateHigh

More than 5 % of tool calls failed (timeouts, unavailable services, errors).
Refusals for lack of access and bad arguments from the model are not counted.

1. Which tool? In Prometheus: `sum by (tool) (rate(finops_tool_calls_total{outcome="failed"}[5m]))`.
2. `query_cost`, `compare_periods`, `explain_allocation` and the other cost tools read
   Gold. Look for `QueryTimeout` / `QueryFailed` in the API log. A replaced Gold
   file is picked up automatically; a corrupt one fails every query: restore the
   newest Gold backup.
3. `search_documents` reads the document index: `/readyz` shows `index`.
4. `create_ticket`: Jira is down or the token expired (`FINOPS_JIRA_*`). The gateway
   retries a temporary error a few times; after that the proposal is marked
   `failed` and the reviewer is told. Once Jira is back, the user asks again for a
   new proposal; Jira tickets are de-duplicated by proposal id, so a proposal that
   did get a ticket never gets a second one.

Answers stay safe meanwhile: a failed tool means "could not answer", never a
guessed number.

### FinopsSimpleQuestionsSlow

P95 of simple questions above 10 s for 15 minutes.

1. Model latency or load? Compare `rate(finops_request_seconds_sum[15m]) /
   rate(finops_request_seconds_count[15m])` by `kind` with request volume
   (`sum(rate(finops_requests_total[15m]))`).
2. One worker serves about 5 requests a second. Above that, raise `FINOPS_WORKERS`
   (and `FINOPS_REDIS_URL`, so the rate limit stays shared), then
   `docker compose up -d api`.
3. Slow model provider: check its status page.

### FinopsMultiStepQuestionsSlow

P95 of multi-step questions above 30 s. Same checks as
[FinopsSimpleQuestionsSlow](#finopssimplequestionsslow); multi-step questions
make more model and tool calls, so a slow model shows here first.

### FinopsModelRepliesFailing

More than 10 % of model replies failed their schema or the call failed.

1. Which model? `sum by (model, ok) (rate(finops_model_calls_total[10m]))`.
2. Provider errors (429, 5xx, expired key) appear in the API log. A spend limit
   reached in the provider's console also shows as errors.
3. After a model or prompt change: roll back (the prompt version is in every
   task's `versions`), then run the evaluation before trying again.

### FinopsTasksFailing

More than 5 % of requests ended as `failed` (the target is 95 % completion).

1. Usually a symptom of one of the alerts above: check those first.
2. Otherwise group failures by intent: `sum by (intent) (rate(finops_requests_total{status="failed"}[30m]))`,
   and read a few failed tasks' audit trails (see [First steps](#first-steps-for-any-alert)).
3. A new failure pattern becomes a Golden Set case before it is fixed.

### FinopsCostPerRequestHigh

Model spend above about 5 US cents a request over an hour
(needs `FINOPS_MODEL_PRICES`).

1. Which model? `sum by (model) (increase(finops_model_cost_usd_total[1h]))`, and
   tokens by direction: `sum by (model, direction) (increase(finops_model_tokens_total[1h]))`.
2. Usual causes: a prompt change that sends more context, more retries after
   schema failures (see [FinopsModelRepliesFailing](#finopsmodelrepliesfailing)),
   or a model setting changed to a larger model.
3. Per-user daily token budgets (`FINOPS_DAILY_TOKEN_BUDGET`) cap the damage; lower
   them if one user drives the spend (`finops_rate_limited_total{reason="daily_tokens"}`).

### FinopsCostDataLate

A source's last closed month was not published by the deadline
(`FINOPS_PUBLISH_DEADLINE_DAY`, the 25th). Answers say which month is the latest
closed one, so nothing wrong is said, but recent months are missing.

1. Was a load tried? Check the `ingest` job's output, or the notification
   "billing data was not loaded".
2. If it failed, follow [Billing load failed](#billing-load-failed).
3. If the export is late at the provider, there is nothing to fix here; tell
   finance and load it when it arrives.

## Scheduled jobs

### Billing load failed

`docker compose run --rm ingest load ...` exited 1 and sent a notification. The
month is not published and the Gold file is unchanged. The JSON report lists
each issue:

| Issue | Meaning | Fix |
|---|---|---|
| `reconciliation_mismatch` | Billed cost of an account differs from its invoice | Wrong or partial export, or the wrong invoice file. Re-export the whole month; check the invoice total includes tax and credits |
| `reconciliation_missing_invoice` / `_missing_billing_data` | An account is in only one of the two files | Add the invoice line, or the account's export file (`--export` can be repeated) |
| `wrong_period` | Rows from another billing month | Export exactly one month |
| `no_fx_rate` | A currency without a month-end rate | Pass `--fx-rates` |
| `period_not_closed` | Finance has not closed the month yet | Wait for the close date |
| `unreadable_amount` / `unreadable_date` / `missing_columns` | Not a FOCUS export, or a damaged file | Re-export in FOCUS 1.x |

Warnings (missing or unknown project tags) do not block the load; the report's
`tag_coverage_pct` shows how much cost went to the shared pool. Rerun with
`--dry-run` until there are no errors, then without it.

### Restore drill failed

The weekly drill restores the newest backup into a scratch database and checks
it against the live system. The notification lists the failed checks:

| Check | Meaning | Fix |
|---|---|---|
| backup older than 26 h | The nightly `backup` job is not running or failing | Check the cron entry and `docker compose run --rm backup` by hand |
| `tables` / `migrations` | The dump is incomplete or cannot be upgraded | Take a new backup now and rerun the drill; keep the bad dump for analysis |
| `audit_chain` | The backup's audit trail does not verify | The dump was changed after it was taken, or the trail was tampered with before it. Treat as a security incident |
| `audit_anchor` | The backup's latest audit event is not in the live chain | The backup is from another system, or the live audit trail was rewritten: compare with an anchor kept elsewhere (`python -m finops_agent.persistence.audit_chain --anchor`). Security incident |
| `tasks_rows` | The backup is empty while live is not | `DATABASE_URL` of the backup job points at the wrong database |
| `gold_totals` | The Gold backup differs from live for a month with the same snapshot | The Gold file changed outside the import. Find out how; restore the matching backup |

Run the drill by hand:

```bash
docker compose run --rm restore-drill restore && docker compose run --rm restore-verify; docker compose run --rm restore-drill drop
```

### Notifications not arriving

`docker compose run --rm notify-dispatch` prints how many were sent and failed.
A notification is retried 5 times. Check `FINOPS_NOTIFY_WEBHOOK_URL` (https only)
or the SMTP settings; without a channel, notifications only go to the log.

## Procedures

### Restore from a backup

1. Stop the API and jobs: `docker compose stop api`.
2. Database:

   ```bash
   docker compose run --rm backup pg_restore --clean --if-exists --no-owner -d "postgresql://finops:<password>@postgres:5432/finops" /backups/<file>
   ```

3. Gold (real billing data only): unpack the matching `gold-<time>.duckdb.gz` over
   the Gold file on the `appdata` volume.
4. `docker compose up -d api`, then check `/readyz` and that the audit chain
   verifies:

   ```bash
   docker compose run --rm --entrypoint python api -m finops_agent.persistence.audit_chain
   ```

### Roll back a release

Start the previous image tag (see `deploy/README.md`, "Releases"). Migrations only
go forward: if the release added one, restore the backup taken before the
upgrade as well.

### Rotate the demo signing key

Demo mode only. Removing `/data/keys/signing.pem` signs everyone out; a new key is
created on the next start:

```bash
docker compose exec api sh -c 'mv /data/keys/signing.pem /data/keys/signing.pem.old' && docker compose restart api
```

With an identity provider, keys rotate at the provider; the API refetches them.

### Someone hits the rate limit or token budget

429 responses carry `Retry-After`. Limits: `FINOPS_RATE_LIMIT_PER_MINUTE` (30) and
`FINOPS_DAILY_TOKEN_BUDGET` (1,000,000 tokens a day). Raise them in `.env` and
`docker compose up -d api`. `finops_rate_limited_total` shows how often they bite.
