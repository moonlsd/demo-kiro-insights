# 4. Metrics catalog

## 4.1 Daily metrics → index `kiro-daily-YYYY`

One document per OTLP datapoint: one user, one client type, one metric, one day, and for breakdown metrics one breakdown value. `metric` is the Kiro name without the `kiro.daily.` prefix.

| `metric` | Kind | `breakdown_type` | Meaning | Aggregate with |
|---|---|---|---|---|
| `credits` | SUM | none | Credits used. **Use for totals.** | sum |
| `overage_credits` | SUM | none | Overage credits used | sum |
| `messages` | SUM | none | Total messages | sum |
| `conversations` | SUM | none | Chat conversations | sum |
| `model_messages` | SUM | model | Messages per model | sum |
| `model_credits` | SUM | model | Credits per model, including `unallocated`. Model mix only. | sum |
| `tool_calls` | SUM | tool | Tools the model asked for | sum |
| `requests_with_tools` | SUM | none | Requests that called at least one tool | sum |
| `answers_cut_off` | SUM | none | Answers stopped at the output limit | sum |
| `avg_response_ms` | GAUGE | none | Average response time for the user and day | **never sum**; use events for latency |
| `client_version_seen` | SUM (=1) | client_version | Client versions in use | unique count of `user_id` |
| `tool_calls_client` | SUM | tool | Tool calls the client ran | sum |
| `tool_errors_client` | SUM | tool | Tool call errors | sum |
| `tool_duration_ms_avg_client` | GAUGE | tool | Average tool duration | avg (approximate) |
| `tool_calls_by_kind_client` | SUM | tool_kind | BUILTIN, MCP, SKILL | sum |
| `tool_duration_by_kind_ms_avg_client` | GAUGE | tool_kind | Average duration per kind | avg (approximate) |
| `tool_calls_by_outcome_client` | SUM | tool_outcome | COMPLETED, ERROR, ABORT… | sum |
| `tool_errors_by_type_client` | SUM | error_type | Errors by type | sum |
| `mcp_server_calls_client` / `_errors_client` | SUM | mcp_server | Calls and errors per MCP server | sum |
| `mcp_server_duration_ms_avg_client` | GAUGE | mcp_server | Average duration per server | avg (approximate) |
| `skill_calls_client` | SUM | skill | Skill loads | sum |
| `tool_calls_by_agent_mode_client` | SUM | agent_mode | VIBE, SPEC, PLAN… | sum |

### Fields on every daily document

| Field | Type | From |
|---|---|---|
| `activity_date` | date (yyyy-MM-dd) | Kiro `date` attribute (UTC). Dashboard time field. |
| `activity_year` | keyword | Used for the yearly index name |
| `metric`, `name`, `kind`, `value` | keyword, keyword, keyword, double | Metric short name, full name, SUM/GAUGE, value |
| `time` | date_nanos | Datapoint time (23:59:59.999999999 of the activity day) |
| `user_id`, `user_email` | keyword | `kiro.user.id`, `kiro.user.email` |
| `client_type` | keyword | KIRO_IDE, KIRO_CLI, KIRO_WEB, KIRO_CREW, PLUGIN |
| `user_new` | boolean | Subscription activated that day |
| `subscription_tier`, `usage_limit`, `overage_enabled`, `overage_cap` | keyword, long, boolean, double | Plan attributes. `usage_limit = 999999` means a pooled user with no individual limit. |
| `breakdown_type`, `breakdown` | keyword | Generic breakdown: model, tool, tool_kind, tool_outcome, error_type, mcp_server, skill, agent_mode, client_version, or none |
| `model_name`, `tool_name`, `tool_kind`, `tool_outcome`, `error_type`, `mcp_server`, `skill_name`, `tool_agent_mode`, `client_version` | keyword | Original breakdown attribute, when present |
| `profile_id`, `account_id` | keyword | Resource attributes `kiro.profile.id`, `kiro.account.id` |
| `doc_id` | keyword | Document `_id` |

Documents replayed from the CSV report (see [12-csv-backfill.md](12-csv-backfill.md)) are identical to the OTel documents: same fields, same `doc_id`.

## 4.2 Real-time events → `kiro-events-chat-YYYY.MM`, `kiro-events-tool-YYYY.MM`

| Field | chat | tool | Notes |
|---|---|---|---|
| `event_time` | ✓ | ✓ | Record time. Dashboard time field. |
| `observed_at`, `ingest_lag_ms` | ✓ | ✓ | When Kiro sent the event, and the delay |
| `event_name` | ✓ | ✓ | `kiro.chat.message` / `kiro.tool.call` |
| `message_id` | ✓ (= `_id`) | ✓ (parent request) | |
| `tool_use_id` | | ✓ (= `_id`) | |
| `user_id`, `client_type`, `conversation_id` | ✓ | ✓ | |
| `user_email`, `client_version`, `model_name`, `root_conversation_id`, `agent_mode` | ✓ | | |
| `credits_used`, `credits_overage`, `tool_call_count`, `response_duration_ms` | ✓ | | numbers |
| `tool_calls` (JSON string), `tool_calls_map` (flat_object) | ✓ | | tools the model asked for in this request |
| `request_subagent`, `answer_cut_off` | ✓ | | booleans |
| `subscription_tier`, `usage_limit`, `overage_enabled`, `overage_cap` | ✓ | | |
| `tool_name`, `tool_kind`, `tool_outcome`, `tool_duration_ms`, `tool_agent_mode`, `error_type`, `mcp_server`, `skill_name`, `source` | | ✓ | |

Records that are neither event type (for example a Kiro connection test) go to `kiro-events-other-*`.

## 4.3 Derived KPIs and where they are shown

| KPI | Definition | Dashboard |
|---|---|---|
| Active users | Unique `user_id` where `metric:messages` | Executive, Users |
| DAU by client | Same, per day, split by `client_type` | Executive |
| Credits, overage, messages, conversations | Sum of `value` for that metric | Executive |
| New users | Unique `user_id` with `user_new:true` | Executive |
| Credits by tier / client | Sum of `credits` split by `subscription_tier` / `client_type` | Executive |
| Per-user credits vs limit, active days | Table: sum credits, max `usage_limit`, unique `activity_date` | Users |
| Users in overage | `overage_credits` > 0 | Users |
| Model mix | `model_messages`, `model_credits` by `breakdown` | Executive, Models & tools |
| Tool / MCP / skill usage and errors | `*_client` metrics by `breakdown` | Models & tools |
| Agent-mode adoption | `tool_calls_by_agent_mode_client` | Models & tools |
| Live requests, credits, users | Count / sum on chat events | Live |
| Latency p50/p95/p99 | Percentiles of `response_duration_ms` | Live |
| Live tool failures, MCP health | Tool events by `tool_outcome`, `mcp_server` | Live |
| Data completeness | Unique `activity_date` in range, docs per day, tool-call delay | Data quality |

**Plan utilization %** (credits ÷ limit) can't be computed by a classic visualization. Use the alert monitor `kiro-users-high-utilization`, or this PPL in **Query Workbench**:

```sql
source = kiro-daily-*
| where metric = 'credits' and usage_limit < 999999 and activity_date >= '2026-11-01'
| stats sum(value) as credits, max(usage_limit) as credit_limit by user_email
| eval utilization_pct = credits * 100 / credit_limit
| sort - utilization_pct
```

## 4.4 Rules for reading the data

- Daily metrics are the totals for billing. Events are best effort; event-based totals can be lower.
- A user who uses two clients has two datapoints per metric per day. "Per user" figures add them up; unique counts handle this automatically.
- Idle licences are not visible: OTel only contains users who did something. Use the subscription CSV in the Kiro console, or CUR.
- Days are UTC.

## 4.5 Data quality

- **Days with data** must equal the number of days in the range (excluding today). A gap means a failed daily export; Kiro retries 3 times and never resends.
- **Tool-call delay** is normally small; up to 45 minutes is expected when clients report late.
- The monitor `kiro-daily-data-missing` fires at 02:30 UTC if yesterday has no documents.
