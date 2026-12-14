# Kiro Insights PoC

Dashboards for Kiro Enterprise usage on Amazon OpenSearch Service. The data comes from Kiro's two OpenTelemetry exports (daily metrics and real-time events). Kiro's CSV report is replayed through the same pipeline to fill days the OTel export missed.

```mermaid
flowchart LR
    subgraph kiro["Kiro (us-east-1)"]
        KIRO["Kiro service"]
        S3[("S3 CSV bucket")]
        BRIDGE["Lambda csv-bridge"]
    end
    subgraph platform["Platform (ap-southeast-1)"]
        CF["CloudFront<br/>edge token check"]
        ALB["Internal ALB"]
        COL["OTel Collector<br/>ECS Fargate"]
        OSI["OpenSearch Ingestion"]
        OS["OpenSearch + Dashboards"]
    end
    KIRO -- "OTel metrics and events" --> CF
    KIRO -- "CSV report" --> S3
    S3 --> BRIDGE
    BRIDGE -- "OTLP" --> CF
    CF --> ALB --> COL --> OSI --> OS
```

Full diagram and component roles: [docs/03-architecture.md](docs/03-architecture.md).

**Scope.**
- **Ingress:** the PoC uses a public, token-protected CloudFront endpoint. Production uses AWS PrivateLink by default, with the domain, certificate and endpoint service provided by the customer ([docs/11](docs/11-ingress-security.md)).
- **User identities:** stored as Kiro sends them. Masking them and enriching users from an external IdP are customer responsibilities ([docs/05](docs/05-transformer.md#55-user-identity-what-is-in-scope)).

## Dashboards

The PoC installs 5 dashboards in OpenSearch Dashboards. The screenshots below show simulated data for 25 users (`simulate daily` and `simulate events`).

**Dashboard list.** The 5 Kiro dashboards with their descriptions.

![Dashboards list in OpenSearch Dashboards](docs/images/dashboards-list.png)

**Kiro - Executive summary** (last 30 days). Active users, credits, overage, messages and conversations, with daily active users by client type and daily credits by subscription tier.

![Kiro - Executive summary dashboard](docs/images/executive-summary.png)

**Kiro - Users and utilization** (last 2 weeks). Per-user credits, credit limit, active days and overage cap, and the users who went into overage.

![Kiro - Users and utilization dashboard](docs/images/users-and-utilization.png)

**Kiro - Live activity** (last 3 hours). Real-time events: LLM requests, credits, p95 response time, tool calls and answers cut off, with requests per minute by model and response time percentiles.

![Kiro - Live activity dashboard](docs/images/live-activity.png)

The other two dashboards, **Kiro - Models, tools and MCP** and **Kiro - Data quality**, are described in [docs/06 §6.4](docs/06-deployment-guide.md#64-smoke-test-with-synthetic-data).

## Quick start

Prerequisites: AWS CLI v2, Node.js 20+, Python 3.10+, and administrator access to the account that holds the Kiro profile. If VPC Block Public Access is on in the platform Region, read [docs/11 §11.3](docs/11-ingress-security.md#113-vpc-block-public-access) first.

```bash
cd <repository-root>                                             # the directory with scripts/ and infra/
export AWS_PROFILE=<kiro-account-profile>
python3 scripts/kiro_poc.py validate-pipeline                    # pipeline YAML check, about 1 min
./scripts/deploy.sh --bootstrap                                  # about 45-60 min; later runs without --bootstrap

python3 scripts/kiro_poc.py simulate daily --days 14 --users 25  # demo data, OTel daily path
python3 scripts/kiro_poc.py simulate events --minutes 5          # live events
python3 scripts/kiro_poc.py simulate csv --days 1 --users 25     # CSV backfill path
python3 scripts/kiro_poc.py verify                               # health check; diagnose if data is missing

python3 scripts/kiro_poc.py kiro-console                         # values for the Kiro console (step 6.5)
python3 scripts/kiro_poc.py delete-sim-data                      # before relying on real data
```

- Step-by-step guide: [docs/06-deployment-guide.md](docs/06-deployment-guide.md).
- All commands: [docs/15-helper-commands.md](docs/15-helper-commands.md).
- When something fails: [docs/08-troubleshooting.md](docs/08-troubleshooting.md).
- Teardown: `./scripts/destroy.sh`, after turning off the Kiro exports.

## Helper commands (`python3 scripts/kiro_poc.py <command>`)

| Group | Commands |
|---|---|
| Setup | `validate-pipeline`, `bootstrap`, `sync-kiro-secrets`, `kiro-console`, `outputs` |
| Demo data | `simulate daily\|events\|csv`, `csv-backfill`, `delete-sim-data` |
| Checks and repair | `verify`, `diagnose`, `refresh-index-patterns`, `recreate-indices`, `restart-pipeline` |

Details, effects (read-only, changes, destructive) and when to use each: [docs/15-helper-commands.md](docs/15-helper-commands.md).

## Options (`infra/cdk.json` → `context.kiroInsights`)

| Key | Default | Purpose |
|---|---|---|
| `kiroAccount`, `platformAccount` | current account | Two-account production layout ([docs/13](docs/13-multi-account.md)) |
| `kiroRegion`, `platformRegion` | us-east-1, ap-southeast-1 | Kiro profile Region; data Region |
| `edgeTokenCheck` | true | Reject requests without a valid Kiro token at CloudFront ([docs/11](docs/11-ingress-security.md)) |
| `csvBackfill` | true | CSV report bucket and backfill Lambda ([docs/12](docs/12-csv-backfill.md)) |
| `vpcBpaExclusion` | true | VPC Block Public Access exclusion for the PoC VPC only. Needed because the PoC account has `block-ingress` in ap-southeast-1; set `false` where BPA is off ([docs/11](docs/11-ingress-security.md#113-vpc-block-public-access)) |
| `alertEmail` | "" | E-mail for alerts ([docs/14](docs/14-alerting-email.md)) |
| `opensearchInstanceType`, `opensearchDataNodes`, `opensearchVolumeGb` | t3.medium.search, 1, 20 | Domain size |
| `collectorDesiredCount`, `osiMinUnits`, `osiMaxUnits`, `archiveRetentionDays` | 1, 1, 2, 90 | Collector tasks, pipeline capacity, raw-archive retention |

## Layout

| Path | Contents |
|---|---|
| `docs/` | 15 documents: research, options, architecture, metrics, transformer, deployment, demo, troubleshooting, production hardening, decisions, ingress security and VPC BPA, CSV backfill, multi-account, alerting, command reference ([index](docs/README.md)); dashboard screenshots in `docs/images/` |
| `infra/` | AWS CDK (TypeScript): `KiroInsights-KiroSide` (Kiro account, us-east-1) and `KiroInsights-Platform` (ap-southeast-1) |
| `collector/collector.yaml` | OpenTelemetry Collector config: auth, filter, transforms, SigV4 export |
| `pipeline/kiro-insights-pipeline.yaml` | OpenSearch Ingestion pipeline: archive, flatten, routing, idempotent writes, retries and DLQ |
| `edge/edge-auth.js` | CloudFront Function (JS 2.0 runtime): method, path and token-digest check |
| `csv-bridge/handler.py` | Lambda: Kiro CSV report → OTLP daily metrics |
| `opensearch/` | Index templates, ISM policies, alert monitors, Dashboards saved objects (generator + NDJSON) |
| `scripts/` | `deploy.sh`, `destroy.sh`, `kiro_poc.py` |
| `simulator/kiro_sim.py` | Synthetic Kiro daily metrics, real-time events and CSV reports (stdlib only) |
| `local/` | Local tests without AWS: collector transforms, CSV/OTel equivalence, edge function |

## Status

### Tested locally

| Check | Result |
|---|---|
| Collector config validated with `otelcol-contrib 0.166.0` | Passed |
| `local/run-local-test.sh`: renaming, `doc_id` uniqueness, 401 without token, non-Kiro data dropped | Passed |
| `local/test_csv_equivalence.py`: OTel path and CSV bridge (3 days × 8 users) | Passed: 434 = 434 documents, identical IDs and values |
| `node local/test-edge-auth.cjs`: CloudFront JS 2.0 syntax check and 8 token, method and path cases | Passed |
| CDK `tsc` and `cdk synth` of both stacks | Passed (expected E1029 warnings) |

### Verified on the deployed PoC (account with VPC BPA `block-ingress`, ap-southeast-1)

| Check | Result |
|---|---|
| `validate-pipeline` | Valid, after two fixes (`traces_path`, placeholder endpoint format) |
| Deploy of both stacks | Succeeded with `vpcBpaExclusion: true` |
| CloudFront edge check | 401 without token, 200 with token, after the JS 2.0 runtime fix |
| Simulated daily metrics, events and CSV → OpenSearch | Documents written, after the `kiro_ingest` bulk-permission fix |
| Dashboards | All 5 working: after the index-pattern field refresh, and for Live activity after `recreate-indices` of the events indices |
| Kiro Test connection and real Kiro data | Not run yet (step 6.5) |

### Fixed during deployment (now in the code)

| Issue | Fix |
|---|---|
| Pipeline validation errors | `traces_path` added; placeholder endpoint in AWS format |
| CloudFront VPC origin blocked by VPC Block Public Access | Opt-in VPC-only exclusion (`vpcBpaExclusion`) and a preflight check in `deploy.sh` |
| CloudFront 503 `FunctionExecutionError` | Edge function rewritten without `for...of`; syntax check in the local test |
| Pipeline writes denied (`indices:data/write/bulk`) | Bulk permission added to the `kiro_ingest` role |
| Sink blocked indefinitely on a failing batch | `max_retries: 16` and a DLQ on every OpenSearch sink |
| Widgets: `Could not locate that index-pattern-field` | `bootstrap` stores the index-pattern field lists (`refresh-index-patterns`) |
| Widgets: `Saved field ... is invalid for use with the aggregation` | `bootstrap` applies templates before the pipeline may write; `verify` and `bootstrap` flag affected indices; `recreate-indices` repairs them |
