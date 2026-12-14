# Kiro Insights PoC: documentation

| # | Document | Contents |
|---|---|---|
| 1 | [01-research-kiro-telemetry.md](01-research-kiro-telemetry.md) | What Kiro Enterprise can export, endpoint rules, payload content |
| 2 | [02-options-compared.md](02-options-compared.md) | CloudWatch, Grafana, Elastic and OpenSearch options, and why OpenSearch (O1) |
| 3 | [03-architecture.md](03-architecture.md) | PoC architecture, design decisions, **validity of us-east-1 → ap-southeast-1** |
| 4 | [04-metrics-catalog.md](04-metrics-catalog.md) | Every metric and field, derived KPIs, reading rules, data quality |
| 5 | [05-transformer.md](05-transformer.md) | Collector and ingestion transforms, document IDs, local testing, schema changes |
| 6 | [06-deployment-guide.md](06-deployment-guide.md) | Step-by-step deployment, Kiro console settings, smoke test, cost, teardown |
| 7 | [07-demo-script.md](07-demo-script.md) | 20-minute demo flow |
| 8 | [08-troubleshooting.md](08-troubleshooting.md) | Symptoms by stage (deploy, data, dashboards, Kiro and CSV), VPC Block Public Access, token rotation |
| 9 | [09-production-hardening.md](09-production-hardening.md) | Gaps between the PoC and production |
| 10 | [10-open-questions.md](10-open-questions.md) | Decisions taken, and the items still open |
| 11 | [11-ingress-security.md](11-ingress-security.md) | How the public endpoint accepts only Kiro's traffic; PrivateLink design and customer guideline for production |
| 12 | [12-csv-backfill.md](12-csv-backfill.md) | CSV report as backfill source: bridge design, column mapping, operations |
| 13 | [13-multi-account.md](13-multi-account.md) | Production split into Kiro and observability accounts |
| 14 | [14-alerting-email.md](14-alerting-email.md) | E-mail alerting setup, monitors, testing |
| 15 | [15-helper-commands.md](15-helper-commands.md) | Every script and `kiro_poc.py` command: what it does, its effect, when to use it; reading `diagnose`; local tests |
