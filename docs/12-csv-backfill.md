# 12. CSV report as backfill source

## 12.1 Why

Kiro tries each daily OpenTelemetry export up to 3 times and then gives up on that day. The CSV report carries the same daily totals. Turning both on, and replaying the CSV through the same pipeline, closes that gap without a second storage path.

## 12.2 Design

```mermaid
flowchart TB
    KIRO["Kiro (us-east-1)"]
    S3[("S3 CSV bucket")]
    SEC["Secret kiro-insights/otel-metrics<br/>endpoint and token"]
    BRIDGE["Lambda kiro-insights-csv-bridge<br/>Kiro account, us-east-1<br/>reads each row by header name, emits the same<br/>kiro.daily.* datapoints Kiro's OTel export sends"]
    CF["CloudFront"]
    COL["Collector"]
    OSI["OpenSearch Ingestion"]
    IDX[("kiro-daily-YYYY")]

    KIRO -- "CSV report, 02:00 UTC" --> S3
    S3 -- "ObjectCreated<br/>prefix kiro/AWSLogs/, suffix .csv" --> BRIDGE
    SEC -.-> BRIDGE
    BRIDGE -- "OTLP/HTTP JSON" --> CF
    CF --> COL --> OSI --> IDX
```

Object key: `s3://<CsvBucketName>/kiro/AWSLogs/<acct>/KiroLogs/user_report/<region>/YYYY/MM/DD/00/*.csv`.

- **One pipeline.** CSV data goes through the same collector, so it gets the same renaming, `doc_id`, raw archive and dead-letter queue.
- **Same document IDs.** The collector's `doc_id` is built from date, user, client, metric and a normalized breakdown (lowercase, `-` and `.` replaced by `_`). A CSV row therefore produces the same `_id` as the matching OTel datapoint:
  - When both arrive, the CSV (02:00 UTC) overwrites the OTel document (00:30 UTC) with the same value.
  - When the OTel export missed a day, the CSV fills it.
- **No new credentials.** The bridge uses the same secret that Kiro uses for the metrics export.
- **Tested.** `local/test_csv_equivalence.py` sends the same synthetic day through both paths and compares the results. On 3 days × 8 users it produced 434 documents on each path, with identical IDs and values.

## 12.3 Column mapping

| CSV column | OTel metric | Attribute |
|---|---|---|
| `Credits_Used`, `Overage_Credits_Used`, `Total_Messages`, `Chat_Conversations` | `credits`, `overage_credits`, `messages`, `conversations` | |
| `Requests_With_Tools`, `Answers_Cut_Off`, `Avg_Response_Ms` (skipped when 0) | `requests_with_tools`, `answers_cut_off`, `avg_response_ms` | |
| `<model>_messages`, `<model>_credits` | `model_messages`, `model_credits` | `kiro.model.name` (`_` → `-`) |
| `<tool>_tool_calls` | `tool_calls` | `kiro.tool.name` |
| `<tool>_tool_calls_client`, `_tool_errors_client`, `_tool_duration_ms_avg_client` | `*_client` | `kiro.tool.name` |
| `<kind>_tool_calls_by_kind_client`, `<kind>_tool_duration_by_kind_ms_avg_client` | | `kiro.tool.kind` (uppercased) |
| `<outcome>_tool_calls_by_outcome_client` | | `kiro.tool.outcome` (uppercased) |
| `<type>_tool_errors_by_type_client` | | `kiro.error.type` |
| `<server>_mcp_server_calls_client`, `_errors_client`, `_duration_ms_avg_client` | | `kiro.mcp.server` |
| `<skill>_skill_calls_client` | | `kiro.skill.name` |
| `<mode>_tool_calls_by_agent_mode_client` | | `kiro.tool.agent_mode` (uppercased) |
| `Client_Version` (`;`-separated) | `client_version_seen` = 1 per version | `kiro.client.version` |
| `UserId`, `Client_Type`, `Date`, `User_Email`, `Subscription_Tier`, `Usage_Limit`, `Overage_Enabled`, `Overage_Cap`, `New_User`, `ProfileId` | (attributes on every datapoint; the profile ARN becomes the resource) | |

Breakdown columns with value 0 are skipped, because Kiro's OTel export sends no datapoint for a model or tool the user didn't use. Unknown columns are ignored. The legacy `by_user_analytic` report in the same bucket is ignored.

## 12.4 Setup

The `KiroInsights-KiroSide` stack creates the bucket, its policy for `q.amazonaws.com` (scoped with `aws:SourceAccount` and `aws:SourceArn`), the Lambda and the S3 trigger (`csvBackfill: true`, the default).

In the Kiro console: **Controls → policy → User activity report → CSV report → Turn on**. Set **CSV destination** to the `CsvDestinationUri` output (`s3://<bucket>/kiro/`), then Save to draft and Publish. `python3 scripts/kiro_poc.py kiro-console` prints the value.

## 12.5 Operations

| Task | Command |
|---|---|
| Re-process one day | `python3 scripts/kiro_poc.py csv-backfill --date 2026-11-20` |
| Re-process all reports in the bucket | `python3 scripts/kiro_poc.py csv-backfill` |
| Demo a gap fill | `simulate daily --days 14 --skip-day <date>`, check **Days with data** on the Data quality dashboard, then `simulate csv --only-day <date>` and refresh |
| Logs | CloudWatch Logs `/kiro-insights/csv-bridge` (Kiro account, us-east-1) |

## 12.6 Limits

- If a model name contains `_` (rather than `-`), the CSV path stores it with `-`. The document ID stays the same, so the stored name follows whichever copy arrived last.
- The raw CSV in the Kiro bucket contains user IDs and emails. Restrict access to that bucket. Lifecycle: 400 days.
- The bridge posts over the public CloudFront endpoint. With PrivateLink, it becomes a pull-based bridge in the platform account ([11-ingress-security.md](11-ingress-security.md#csv-backfill-under-privatelink)).
