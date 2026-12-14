# 1. What Kiro Enterprise can export

Research summary, based on the Kiro documentation as of November 2026. Sources are listed at the end.

## 1.1 Data sources

Kiro has seven sources of activity data. Administrators turn the exports on in the Kiro console under **Controls → policy → Privacy and telemetry → User activity report**, then publish the policy. The older Settings dialog still works but is deprecated.

| Source | Granularity and timing | Destination | Notes |
|---|---|---|---|
| Console dashboard | Organization totals, refreshed hourly (active users daily) | Kiro console only | No per-user detail |
| CSV report | One row per user, client type and day, written at 02:00 UTC | S3 bucket in the profile's account and Region | Same totals as the OTel daily metrics. Columns change from day to day, so read them by header name. |
| **OpenTelemetry daily metrics** | Same totals as the CSV, as `kiro.daily.*` metrics, sent at 00:30 UTC (02:00 UTC before 26 Nov 2026) | Any OTLP endpoint | gRPC or HTTP/protobuf. Delta temporality by default. Up to 3 attempts per day; a failed day is never resent. |
| **OpenTelemetry real-time events** | One `kiro.chat.message` per LLM request (seconds). One `kiro.tool.call` per tool call (up to 45 minutes late) | Any OTLP logs endpoint | OTLP logs over HTTP/protobuf with gzip only. Only for profiles in **us-east-1 and eu-central-1**. Best effort: dropped after ~10 minutes of retries; rare duplicates. |
| Prompt logging | Full prompts and responses | S3 bucket | For audit and compliance, not dashboards |
| CloudTrail | Calls to Kiro's own MCP tools (web search) | Trail or CloudTrail Lake | Does not cover user-added MCP servers |
| CUR 2.0 | Billing lines (`line_item_product_code = 'Kiro'`) | CUR export | The only source that shows idle licences |

None of the exports tells you whether a delivery succeeded. You need your own freshness check (this PoC has one, see [04-metrics-catalog.md](04-metrics-catalog.md#45-data-quality)).

## 1.2 Why this PoC uses OpenTelemetry only

- One delivery mechanism for both daily totals and real-time events, so there is one pipeline to run.
- The daily OTel metrics carry the same reconciled totals as the CSV report, so billing-grade figures are not lost.
- The CSV report is still documented as supported. I found no deprecation notice; only the older `by_user_analytic` report is called legacy. Keeping the CSV export on costs little and is Kiro's documented way to fill a day the OTel export missed. Whether to keep it is an open decision ([10-open-questions.md](10-open-questions.md)).

## 1.3 Rules Kiro imposes on the receiving endpoint

From [Prepare credentials](https://kiro.dev/docs/enterprise/monitor-and-track/user-activity/prepare-credentials/) and [Private connectivity](https://kiro.dev/docs/enterprise/monitor-and-track/user-activity/private-connectivity/):

- HTTPS with a **publicly trusted certificate** on a **DNS name**. Self-signed and private-CA certificates, internal IPs and one-word hosts are rejected.
- The endpoint and the authentication header are read from an **AWS Secrets Manager secret** in the profile's account and Region, encrypted with a **customer managed KMS key** that lets `q.amazonaws.com` decrypt through Secrets Manager. One secret per export.
- Secret format: `{"OTEL_EXPORTER_OTLP_ENDPOINT": "https://host", "OTEL_EXPORTER_OTLP_HEADERS": "Name=value"}`. For HTTP/protobuf Kiro appends `/v1/metrics` or `/v1/logs`.
- Kiro **cannot sign with SigV4**, so it can't post directly to AWS endpoints that require SigV4 (OpenSearch Ingestion, Amazon Managed Service for Prometheus).
- Reachability: public internet, or private connectivity (AWS PrivateLink or Amazon VPC Lattice) for profiles in us-east-1 and eu-central-1. This project uses PrivateLink as the private option.

## 1.4 Payload content

- Identifiers (`kiro.user.id`, `kiro.user.email` when known), counts, credits, durations, model names, tool / MCP server / skill names and outcomes.
- No prompts, responses, code or file content. Tool, MCP server and skill names appear as users configured them and can reveal internal project names.

## Sources

- [Monitor per-user activity](https://kiro.dev/docs/enterprise/monitor-and-track/user-activity/)
- [OpenTelemetry metrics](https://kiro.dev/docs/enterprise/monitor-and-track/user-activity/opentelemetry/)
- [Real-time events](https://kiro.dev/docs/enterprise/monitor-and-track/user-activity/real-time-events/)
- [Prepare credentials](https://kiro.dev/docs/enterprise/monitor-and-track/user-activity/prepare-credentials/)
- [Turn on exports](https://kiro.dev/docs/enterprise/monitor-and-track/user-activity/turn-on/)
- [Private connectivity](https://kiro.dev/docs/enterprise/monitor-and-track/user-activity/private-connectivity/)
- [CSV report](https://kiro.dev/docs/enterprise/monitor-and-track/user-activity/csv/)
- [Console dashboard](https://kiro.dev/docs/enterprise/monitor-and-track/dashboard/), [Prompt logging](https://kiro.dev/docs/enterprise/monitor-and-track/prompt-logging/), [CloudTrail](https://kiro.dev/docs/enterprise/monitor-and-track/cloudtrail/)
- [Cloud Intelligence Dashboards: Kiro module](https://docs.aws.amazon.com/guidance/latest/cloud-intelligence-dashboards/kiro-user-activity-dashboard.html)

Content was rephrased for compliance with licensing restrictions.
