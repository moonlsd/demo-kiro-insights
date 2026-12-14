# 5. Transformer: collector, ingestion pipeline and index design

## 5.1 Where each step happens

| Step | Component | File |
|---|---|---|
| Bearer-token check (2 tokens, one per export) | Collector `bearertokenauth` | `collector/collector.yaml` |
| Drop anything not from `service.name = kiro-enterprise` | Collector `filter/kiro_only` | same |
| Rename `kiro.user.id` → `user_id` (all `kiro.*` attributes) | Collector `transform/daily`, `transform/events` | same |
| `metric`, `activity_date`, `activity_year`, `breakdown_type`, `breakdown`, `profile_id`, `account_id` | Collector `transform/daily` | same |
| `event_time`, `observed_at`, `ingest_lag_ms` | Collector `transform/events` | same |
| `doc_id` (idempotent `_id`) | Collector | same |
| SigV4 signing to OpenSearch Ingestion | Collector `sigv4auth` | same |
| Edge token check | CloudFront Function | `edge/edge-auth.js` |
| CSV report → same OTLP datapoints | Lambda `kiro-insights-csv-bridge` | `csv-bridge/handler.py` |
| Raw archive to S3 | Ingestion `kiro-entry` | `pipeline/kiro-insights-pipeline.yaml` |
| Move attributes to the top level, drop the OTLP envelope | Ingestion `flatten`, `delete_entries` | same |
| Parse `tool_calls` JSON | Ingestion `parse_json` | same |
| Route chat / tool / other, write with `_id = doc_id`; up to 16 retries, then DLQ | Ingestion sinks | same |
| Mappings (`dynamic: false`), replicas. Applied by `bootstrap` before the pipeline may write, so every index gets them. | Index templates | `opensearch/index-templates/*.json` |
| Retention | ISM | `opensearch/ism/*.json` |

## 5.2 Example: one daily datapoint

Kiro sends (simplified):

```
metric kiro.daily.model_messages, Sum, Delta, value 5
attributes: kiro.user.id=…, kiro.client.type=KIRO_IDE, date=2026-11-23, kiro.user.email=dev001@example.com,
            kiro.subscription.tier=PRO, kiro.usage.limit=1000, kiro.model.name=auto, …
resource:   service.name=kiro-enterprise, kiro.profile.id=…, kiro.account.id=…
```

Stored document in `kiro-daily-2026`. Verified on the deployed PoC: inside the pipeline, the attributes arrive nested under `attributes` (as `kiro_poc.py diagnose` section 2a shows), `flatten` moves them to the top level, and the index name and `_id` resolve from `activity_year` and `doc_id`.

```json
{
  "name": "kiro.daily.model_messages", "kind": "SUM", "value": 5.0,
  "time": "2026-11-23T23:59:59.999999999Z",
  "metric": "model_messages", "activity_date": "2026-11-23", "activity_year": "2026",
  "user_id": "…", "user_email": "dev001@example.com", "client_type": "KIRO_IDE", "user_new": false,
  "subscription_tier": "PRO", "usage_limit": 1000, "overage_enabled": false, "overage_cap": 1000.0,
  "model_name": "auto", "breakdown_type": "model", "breakdown": "auto",
  "profile_id": "…", "account_id": "…", "doc_id": "6b15aa62…"
}
```

## 5.3 Why `doc_id` matters

- Kiro may resend a day (its retries) and doesn't deduplicate; real-time events can arrive twice.
- With `_id = doc_id` and `action: index`, a second copy overwrites the first.
- The simulator is deterministic per day, so re-running it is also safe.
- Replaying the S3 archive into OpenSearch produces no duplicates.

## 5.4 Testing the transforms locally (no AWS needed)

```bash
# Download otelcol-contrib 0.166.0 for your OS from
# https://github.com/open-telemetry/opentelemetry-collector-releases/releases/tag/v0.166.0
OTELCOL=/path/to/otelcol-contrib ./local/run-local-test.sh
# Output: local/out/daily.jsonl and local/out/events.jsonl (transformed OTLP JSON)
```

The script starts the collector with `local/collector-local-override.yaml`, which replaces the OpenSearch Ingestion exporters with file exporters, sends simulated data, and checks that a request without a token is rejected (HTTP 401).

## 5.5 User identity: what is in scope

The pipeline stores user identifiers exactly as Kiro sends them:
- `user_id`: the IAM Identity Center user ID, or the external IdP's user ID when the profile signs in through one.
- `user_email`: when Kiro can find it.

These are **customer responsibilities** and are not part of the PoC:

| Topic | Integration point, for the customer's implementation |
|---|---|
| Masking or pseudonymizing identities | OpenSearch fine-grained access control (field-level security, field masking) on reader roles, or a hashing step in the collector's `transform/daily` and `transform/events` before `doc_id` is computed |
| Enriching users with IdP metadata (department, manager, cost center) | Join on `user_id`. For example: an OpenSearch Ingestion `translate` processor with a mapping file in S3 exported from the IdP, a lookup index joined at query time, or a scheduled job that updates documents |

## 5.6 Changing the schema

When Kiro adds an attribute:

1. The collector renames it automatically (`kiro.foo.bar` → `foo_bar`).
2. The ingestion pipeline keeps it (only the OTLP envelope is deleted).
3. OpenSearch keeps it in `_source` but doesn't index it (`dynamic: false`), so nothing fails.
4. To query it, add the field to the index template and run `python3 scripts/kiro_poc.py bootstrap`. New indices pick it up; for the current index, update its mapping with `PUT kiro-daily-2026/_mapping`.
