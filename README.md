# Kiro Insights PoC

Dashboards for Kiro Enterprise usage on Amazon OpenSearch Service. The data comes from Kiro's two OpenTelemetry exports (daily metrics and real-time events). Kiro's CSV report is replayed through the same pipeline to fill days the OTel export missed.

```
Kiro (us-east-1) ─OTel─► CloudFront (edge token check) → internal ALB → OTel Collector (ECS Fargate)
      └─CSV─► S3 → Lambda csv-bridge ─OTLP─┘          → OpenSearch Ingestion → OpenSearch + Dashboards (ap-southeast-1)
```

## Quick start

```bash
export AWS_PROFILE=<kiro-account-profile>
./scripts/deploy.sh --bootstrap                                  # ~45-60 min
python3 scripts/kiro_poc.py simulate daily --days 14 --users 25  # demo data (OTel path)
python3 scripts/kiro_poc.py simulate events --minutes 5          # live events
python3 scripts/kiro_poc.py simulate csv --days 1 --users 25     # CSV backfill path
python3 scripts/kiro_poc.py verify
python3 scripts/kiro_poc.py kiro-console                         # values for the Kiro console
```

Full instructions: [docs/06-deployment-guide.md](docs/06-deployment-guide.md). All docs: [docs/README.md](docs/README.md).

**Scope.** The PoC uses a public, token-protected CloudFront endpoint. Production uses AWS PrivateLink by default, with the domain, certificate and endpoint service provided by the customer ([docs/11](docs/11-ingress-security.md)). Masking user identities and enriching users from an external IdP are customer responsibilities ([docs/05](docs/05-transformer.md#55-user-identity-what-is-in-scope)).

## Options (`infra/cdk.json` → `context.kiroInsights`)

| Key | Default | Purpose |
|---|---|---|
| `kiroAccount`, `platformAccount` | current account | Two-account production layout ([docs/13](docs/13-multi-account.md)) |
| `kiroRegion`, `platformRegion` | us-east-1, ap-southeast-1 | Kiro profile Region; data Region |
| `edgeTokenCheck` | true | Reject requests without a valid Kiro token at CloudFront ([docs/11](docs/11-ingress-security.md)) |
| `csvBackfill` | true | CSV report bucket and backfill Lambda ([docs/12](docs/12-csv-backfill.md)) |
| `vpcBpaExclusion` | true | VPC Block Public Access exclusion for the PoC VPC only; needed because the account has `block-ingress` in ap-southeast-1 ([docs/11](docs/11-ingress-security.md#113-vpc-block-public-access)) |
| `alertEmail` | "" | E-mail for alerts ([docs/14](docs/14-alerting-email.md)) |

## Layout

| Path | Contents |
|---|---|
| `docs/` | Research, options, architecture, metrics, transformer, deployment, demo, troubleshooting, ingress security, CSV backfill, multi-account, alerting |
| `infra/` | AWS CDK (TypeScript): `KiroInsights-KiroSide` (Kiro account, us-east-1) and `KiroInsights-Platform` (ap-southeast-1) |
| `collector/collector.yaml` | OpenTelemetry Collector config: auth, filter, transforms, SigV4 export |
| `pipeline/kiro-insights-pipeline.yaml` | OpenSearch Ingestion pipeline: archive, flatten, routing, idempotent writes, DLQ |
| `edge/edge-auth.js` | CloudFront Function: method, path and token-digest check |
| `csv-bridge/handler.py` | Lambda: Kiro CSV report → OTLP daily metrics |
| `opensearch/` | Index templates, ISM policies, alert monitors, Dashboards saved objects (generator + NDJSON) |
| `scripts/` | `deploy.sh`, `destroy.sh`, `kiro_poc.py` (bootstrap, secrets sync, simulate, csv-backfill, verify, cleanup) |
| `simulator/kiro_sim.py` | Synthetic Kiro daily metrics, real-time events and CSV reports (stdlib only) |
| `local/` | Local tests without AWS: collector transforms, CSV/OTel equivalence, edge function |

## What was tested before delivery

| Check | Result |
|---|---|
| Collector config validated with `otelcol-contrib 0.166.0` (file and env-provided config) | Passed |
| `local/run-local-test.sh`: renaming, `doc_id` uniqueness, 401 without token, non-Kiro data dropped, records without `date` or event name | Passed |
| `local/test_csv_equivalence.py`: same synthetic data through the OTel path and the CSV bridge (3 days × 8 users) | Passed: 434 = 434 documents, identical IDs and values |
| `node local/test-edge-auth.cjs`: valid/invalid tokens, methods, paths | Passed (8 cases) |
| CDK `tsc` and `cdk synth` of both stacks (offline, dummy account) | Passed (expected E1029 warnings, see troubleshooting) |
| Dashboards saved objects: 3 index patterns, 48 visualizations, 5 dashboards, no dangling references | Passed |
| Deployment to AWS, OpenSearch Ingestion pipeline validation, Dashboards rendering, CloudFront Function at the edge, Kiro Test connection | **Not run** (no AWS credentials used). Run `kiro_poc.py validate-pipeline` before the first deploy. |
