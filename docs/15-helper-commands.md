# 15. Command reference

All commands run from the repository root (the directory that contains `scripts/` and `infra/`). AWS credentials come from the AWS CLI chain (`AWS_PROFILE`, or `KIRO_AWS_PROFILE` and `PLATFORM_AWS_PROFILE` for two accounts). `python3 scripts/kiro_poc.py` with no arguments prints a short help.

Effect column: **read-only** changes nothing. **changes** creates or updates configuration or data, and is safe to re-run. **disruptive** interrupts ingestion briefly. **destructive** deletes data.

## 15.1 Shell scripts

| Command | Effect | What it does |
|---|---|---|
| `./scripts/deploy.sh [--bootstrap]` | changes | Preflight checks (tools, account confirmation, VPC Block Public Access versus `vpcBpaExclusion`). `--bootstrap` runs `cdk bootstrap` in both Regions. Then `cdk deploy --all`, `kiro_poc.py bootstrap`, `sync-kiro-secrets`, `kiro-console`. One account only; for two accounts see [13-multi-account.md](13-multi-account.md). |
| `./scripts/destroy.sh` | destructive | Deletes both stacks and all their data, then leftover helper log groups and `kiro-insights/*` secrets scheduled for deletion. Asks for confirmation. Turn off the three Kiro exports first ([06-deployment-guide.md](06-deployment-guide.md#67-tear-down)). |
| `./scripts/destroy.sh --check` | read-only | Lists remaining stacks, tagged resources, secrets, log groups and KMS aliases. |

## 15.2 `kiro_poc.py`: setup

| Command | Effect | What it does | When to run |
|---|---|---|---|
| `validate-pipeline` | read-only | Validates `pipeline/kiro-insights-pipeline.yaml` with the OpenSearch Ingestion API. Before the first deploy it uses a placeholder domain endpoint in the AWS format. Prints `"isValid": true` or the errors. | Before every deploy that changes the pipeline YAML |
| `bootstrap` | changes | In this order: index templates (replicas set by node count), replicas of existing `kiro-*` indices, ISM policies, current indices, **mapping check**, `kiro_ingest` role (with bulk permission) and its mapping to the pipeline role, `kiro_viewer` role and `kiro-viewer` user, SNS channel, 4 monitors, dashboards import, **index-pattern field lists**, Dashboards time zone UTC. | Run by `deploy.sh`. Again after changing templates, monitors or dashboards. |
| `sync-kiro-secrets` | changes | Writes `{endpoint, Authorization=Bearer <token>}` into `kiro-insights/otel-metrics` and `kiro-insights/otel-events` (Kiro Region), and the tokens' SHA-256 digests into the CloudFront key value store. | Run by `deploy.sh`. After rotating tokens or changing the endpoint. |
| `kiro-console` | read-only | Prints the secret ARNs, protocol, temporality and CSV destination for the Kiro console. | When connecting Kiro (step 6.5) |
| `outputs` | read-only | Shows the CloudFormation outputs of both stacks. | Any time |

Why `bootstrap` runs in this order: the pipeline's OpenSearch sinks create the current monthly events index as soon as they're allowed to write. If the templates didn't exist yet, that index would get dynamic mappings (`text` fields that dashboards can't aggregate). So templates and indices come before the pipeline role mapping.

## 15.3 `kiro_poc.py`: demo data

| Command | Effect | What it does |
|---|---|---|
| `simulate daily [--days N] [--users N] [--skip-day D ...] [--gzip]` | changes | Sends daily metrics for the past N days (default 14), ending yesterday, for N users (default 25) through CloudFront with the metrics token. Each day's data is the same on every run, so re-runs overwrite rather than duplicate. `--skip-day` leaves a day out (gap-fill demo). |
| `simulate events [--minutes M] [--rate R] [--users N]` | changes | Sends chat and tool-call events for M minutes (default 5) at about R requests per second (default 1), with the events token. |
| `simulate csv [--days N \| --only-day D ...] [--users N]` | changes | Writes Kiro-format CSV reports and uploads them to the CSV bucket under the fake account `000000000000`. The S3 trigger runs the CSV bridge, which replays them through CloudFront. Use the same `--users` as `simulate daily` so the documents line up. |
| `csv-backfill [--date YYYY-MM-DD]` | changes | Invokes the CSV bridge for reports already in the bucket: one day, or all. |
| `delete-sim-data` | destructive | Deletes every `kiro-*` document with `profile_id = sim-profile`, and the simulated CSV files. Real Kiro data isn't touched. Run before relying on real data. |

The simulator can also be run directly (`python3 simulator/kiro_sim.py daily|events|csv --endpoint … --token …`), for example against a local collector. See its `--help`.

## 15.4 `kiro_poc.py`: checks and repair

| Command | Effect | What it does | Use when |
|---|---|---|---|
| `verify` | read-only | Endpoint (401 without token, 200 with token, 403/404 for `GET /`), pipeline `ACTIVE`, collector tasks running, DLQ empty, document counts per index, latest activity date and days with data, index mapping check, CSV reports in the bucket. Exit code 1 if a check fails. `kiro-events-other-*` at 0 is normal. | After deploy, after simulations, after any fix |
| `diagnose [--hours N]` | read-only | Follows the data inside the platform, over the last N hours (default 3): (1) raw archive and DLQ object counts; (2) the first DLQ record with its error; (2a) one raw record, showing the event shape inside the pipeline; (3) all indices with document counts, the `kiro_ingest` mapping and cluster permissions; (4) pipeline metrics per sub-pipeline and processor; (5–6) latest pipeline and collector log errors, grouped with counts and time ranges. | `verify` shows 0 or too few documents |
| `refresh-index-patterns` | changes | Stores the current field list in each Kiro index pattern, like *Refresh field list* in Dashboards Management. | Widgets show `Could not locate that index-pattern-field`; after adding a field to a template |
| `recreate-indices <index> ...` | destructive | Shows each index's document count, asks, deletes the indices, recreates them from the templates, re-checks mappings and refreshes index patterns. Exact names only. | `bootstrap`, `verify` or Dashboards report an index without the template (`Saved field "user_id" is invalid for use with the "Unique Count" aggregation`) |
| `restart-pipeline` | disruptive | Stops and starts the OpenSearch Ingestion pipeline and waits for `ACTIVE` (5–15 minutes). Records waiting in the pipeline buffer are dropped; they remain in the raw archive. Kiro deliveries fail while it is stopped. | A sink stays stuck (for example in a long retry backoff) and a `cdk deploy` isn't otherwise needed |

## 15.5 Reading `diagnose`

| Observation | Meaning | Next step |
|---|---|---|
| `raw/` has 0 objects | Data doesn't reach the pipeline | Section 6 (collector errors), then `verify` endpoint checks |
| `raw/` has objects, DLQ empty, indices at 0, metrics show only `recordsIn` and growing `BlockingBuffer` | A sink can't write and keeps retrying | Section 5 shows why (permission, mapping). Fix it; if the sink is in a long backoff, `cdk deploy KiroInsights-Platform` or `restart-pipeline`, then re-send |
| `documentsSuccess` present for a sub-pipeline | That path works | |
| DLQ has objects | OpenSearch rejected documents | The printed record shows the error; fix the template, then replay from `raw/` |
| `kiro_ingest cluster permissions` flagged as missing bulk permission | Old `bootstrap` | Run `bootstrap` |
| `Unauthenticated request: Missing Authentication Token` in the pipeline log | Unsigned requests to the public pipeline endpoint (probably internet scanners) | Harmless; rejected with 401. Production attaches the pipeline to a VPC. |

## 15.6 Local tests (no AWS)

| Command | Tests |
|---|---|
| `OTELCOL=/path/to/otelcol-contrib ./local/run-local-test.sh` | Collector transforms with file output: renaming, `doc_id`, 401 without token, non-Kiro data dropped. Output in `local/out/`. |
| `OTELCOL=/path/to/otelcol-contrib python3 local/test_csv_equivalence.py` | The OTel path and the CSV bridge produce identical documents |
| `node local/test-edge-auth.cjs` | Edge function: syntax supported by CloudFront Functions 2.0, then 8 token, method and path cases |
| `python3 opensearch/dashboards/build_saved_objects.py` | Regenerates `kiro-insights.ndjson` from the dashboard definitions |

Get `otelcol-contrib 0.166.0` from the [collector releases](https://github.com/open-telemetry/opentelemetry-collector-releases/releases/tag/v0.166.0).
