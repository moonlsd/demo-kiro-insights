# 7. Demo script (about 20 minutes)

Prepare 30 minutes before: deploy, run `simulate daily --days 30 --users 40 --skip-day <a date 5 days ago>`, open the dashboards once as `admin`. Use the same `--users` value for the later `simulate csv`, so the backfilled day has the same users.

| # | Show | How | Talking point |
|---|---|---|---|
| 1 | Architecture | [03-architecture.md](03-architecture.md) diagram | One OTel pipeline for daily and real-time data; Kiro in us-east-1, data in Singapore |
| 2 | Kiro console | Controls → User activity report: both OTel tabs and the CSV tab | No agents on developer machines; admins switch it on centrally |
| 2b | Edge protection | `curl -i -X POST https://<OtlpEndpoint>/v1/metrics` | 401 from CloudFront: only callers with Kiro's token get through ([11-ingress-security.md](11-ingress-security.md)) |
| 3 | Executive summary | Dashboard **Kiro - Executive summary**, last 30 days | Active users, credits, overage, model mix, client split |
| 4 | Users | **Kiro - Users and utilization**, this month | Per-user credits vs limit, overage, active days; PPL utilization query in Query Workbench ([04-metrics-catalog.md](04-metrics-catalog.md#43-derived-kpis-and-where-they-are-shown)) |
| 5 | Models and tools | **Kiro - Models, tools and MCP** | Which MCP servers and skills are used and failing; spec vs vibe adoption |
| 6 | Live | Start `python3 scripts/kiro_poc.py simulate events --minutes 10 --rate 2`, open **Kiro - Live activity** (refresh 30 s) | Requests per model per minute, p95 latency, failing tools within seconds |
| 7 | Idempotency | Note the credits total, re-run `simulate daily --days 30 --users 40`, refresh | Totals don't change: resent data overwrites (`_id = doc_id`) |
| 8 | Read-only access | Sign in as `kiro-viewer` (secret `kiro-insights/opensearch-viewer`) | Same dashboards, no edit rights. Masking and IdP enrichment are left to the customer ([05-transformer.md](05-transformer.md#55-user-identity-what-is-in-scope)). |
| 9 | Alerting | Alerting → Monitors | Missing daily data, no events, tool error rate, users ≥ 75% of limit; SNS delivery |
| 10 | Data quality and gap fill | Prepared with `simulate daily --days 30 --users 40 --skip-day <date>`. Show the missing day in **Kiro - Data quality**, run `simulate csv --users 40 --only-day <date>`, refresh. | Kiro never resends a failed OTel day; the CSV report fills it through the same pipeline with the same document IDs |
| 11 | Real data | If exports are on: filter `profile_id` not `sim-profile` | Real Kiro events appear next to the demo data |

After the demo: `python3 scripts/kiro_poc.py delete-sim-data`.
