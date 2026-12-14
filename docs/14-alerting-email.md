# 14. E-mail alerting

Alerts flow as: OpenSearch Alerting monitor → notification channel **Kiro Insights SNS** (`kiro-insights-sns`) → SNS topic `kiro-insights-alerts` → e-mail subscribers.

```mermaid
flowchart LR
    MON["OpenSearch Alerting monitors<br/>kiro-daily-data-missing<br/>kiro-events-silent<br/>kiro-tool-error-rate<br/>kiro-users-high-utilization"]
    CH["Notification channel<br/>Kiro Insights SNS (kiro-insights-sns)"]
    TOPIC["SNS topic<br/>kiro-insights-alerts"]
    MAIL["E-mail subscribers"]
    MON --> CH
    CH -- "publishes with IAM role<br/>kiro-insights-opensearch-sns-#lt;region#gt;" --> TOPIC
    TOPIC --> MAIL
```

The PoC creates the topic, the IAM role OpenSearch uses to publish (`kiro-insights-opensearch-sns-<region>`), the channel and the monitors. No e-mail is subscribed by default.

## 14.1 Turn on e-mail

Option A, managed by CDK (one address):

```jsonc
// infra/cdk.json -> context.kiroInsights
"alertEmail": "kiro-admins@example.com"
```

```bash
cd infra && npx cdk deploy KiroInsights-Platform
```

Option B, any number of addresses, without redeploying:

```bash
aws sns subscribe --region ap-southeast-1 \
  --topic-arn "$(aws cloudformation describe-stacks --region ap-southeast-1 --stack-name KiroInsights-Platform \
      --query "Stacks[0].Outputs[?OutputKey=='AlertsTopicArn'].OutputValue" --output text)" \
  --protocol email --notification-endpoint someone@example.com
```

Each recipient receives an **AWS Notification - Subscription Confirmation** e-mail and must choose *Confirm subscription*. Until they do, nothing is delivered. Subscriptions added with option B are not managed by CloudFormation and survive redeploys.

## 14.2 Monitors

| Monitor | Schedule (UTC) | Fires when | Throttle |
|---|---|---|---|
| `kiro-daily-data-missing` | 02:30 daily | No `kiro-daily` documents for yesterday | none (once a day) |
| `kiro-events-silent` | every 15 min | No chat events in the last 60 min | 6 h |
| `kiro-tool-error-rate` | every 15 min | ≥ 20 tool calls and > 10 % errors in the last 15 min | 1 h |
| `kiro-users-high-utilization` | 03:00 daily | Any user with an individual limit is at ≥ 75 % of it month to date | none |

To change one, edit its file in `opensearch/monitors/`, then run `python3 scripts/kiro_poc.py bootstrap`. The script updates monitors by name.

Example: fire `kiro-events-silent` only during Hanoi working hours (08:00–18:59, Monday–Friday). Replace its `schedule` with:

```json
"schedule": { "cron": { "expression": "*/15 1-11 * * 1-5", "timezone": "UTC" } }
```

## 14.3 Test the delivery

1. In OpenSearch Dashboards, go to **Alerting → Monitors** and open a monitor.
2. Choose **Edit**. Under the trigger action, choose **Send test message**.
3. Alternatively, check the channel itself under **Notifications → Channels → Kiro Insights SNS → Send test message**.

## 14.4 Other destinations

- **Slack, Microsoft Teams, Amazon Chime:** add a channel under Notifications → Channels, then add an action to the monitor.
- **Chat through AWS:** subscribe AWS Chatbot (Amazon Q Developer in chat applications) to the SNS topic.
