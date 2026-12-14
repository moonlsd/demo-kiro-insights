# 2. Options considered

All options receive both Kiro OpenTelemetry exports. They differ in where daily metrics and real-time events are stored and how much you operate yourself.

## 2.1 Summary

| Option | Daily metrics | Real-time events | Viewer | You operate | Main limitation |
|---|---|---|---|---|---|
| **A. CloudWatch direct** | CloudWatch OTLP metrics (PromQL) | CloudWatch Logs OTLP | CloudWatch dashboards | Nothing (Kiro sends with an API key) | PromQL range max 7 days per query; 500 series per query; monthly reports need an extra S3/Athena step |
| G1. Grafana on managed services | Collector → Amazon Managed Service for Prometheus | Collector → CloudWatch Logs or OpenSearch | Amazon Managed Grafana | Collector | Out-of-order window must be raised; delta→cumulative conversion |
| G2. Self-managed Grafana stack | Prometheus / Mimir | Loki | Grafana | Everything | Highest operations effort |
| E1. Elastic Cloud on AWS | Elastic Managed OTLP endpoint | Not documented by Kiro | Kibana | Nothing / little | SaaS, events path must be tested |
| E2. Self-managed Elasticsearch | Collector → Elasticsearch `/_otlp` | Same (logs preview since 9.5) | Kibana | Everything | Operations effort |
| **O1. Amazon OpenSearch Service** (chosen) | Collector → OpenSearch Ingestion → OpenSearch | Same pipeline | OpenSearch Dashboards | Small collector | Collector needed for SigV4 |

## 2.2 Why O1 for this PoC

- One store for both signals, queried with one tool. Aggregations over any time range (no 7-day PromQL limit).
- Idempotent writes: each document gets a stable `_id`, so Kiro retries and simulator re-runs overwrite instead of duplicating.
- Managed ingestion (OpenSearch Ingestion) with an S3 archive and a dead-letter queue.
- Built-in Alerting, index lifecycle (ISM) and fine-grained access control, all on a managed domain.

The collector is the only component you run. It exists because Kiro can't sign with SigV4 and OpenSearch Ingestion only accepts SigV4.

## 2.3 Option A in short (for comparison)

KMS key + CloudWatch API key + two secrets → Kiro sends daily metrics to `https://monitoring.<region>.amazonaws.com/v1/metrics` and events to `https://logs.<region>.amazonaws.com` with `x-aws-log-group` / `x-aws-log-stream` headers. Dashboards use PromQL widgets (daily) and Logs Insights widgets (events). It has the fewest moving parts but needs a Lambda + Athena step for monthly or chargeback views, and a long-lived API key.

Sources: [CloudWatch PromQL limits](https://docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/CloudWatch-PromQL.html), [OpenSearch Ingestion with an OTel Collector](https://docs.aws.amazon.com/opensearch-service/latest/developerguide/configure-client-otel.html), [Elasticsearch OTLP endpoint](https://www.elastic.co/docs/manage-data/ingest/otlp-endpoint), [AMP out-of-order ingestion](https://docs.aws.amazon.com/prometheus/latest/userguide/AMP-workspace-configuration.html). Content was rephrased for compliance with licensing restrictions.
