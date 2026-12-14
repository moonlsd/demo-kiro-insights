# 6. Deployment guide (PoC)

Time: about 45–60 minutes, most of it waiting for the OpenSearch domain (15–25 min) and CloudFront (5–10 min).

## 6.1 Prerequisites

| Item | Notes |
|---|---|
| AWS account | The account that holds the Kiro profile (the Kiro-side stack must be there). Both stacks deploy to the same account by default. |
| Permissions | Administrator-level access for the deployment (CloudFormation creates IAM roles, KMS keys, OpenSearch, ECS, CloudFront). |
| Kiro admin | Someone who can edit and publish a Kiro **Controls** policy. |
| Tools | AWS CLI v2, Node.js 20+ and npm, Python 3.10+. Docker is **not** needed. |
| Regions | Kiro side: `us-east-1`. Platform: `ap-southeast-1` (change in `infra/cdk.json`). |
| VPC Block Public Access (BPA) | Check the platform Region: `aws ec2 describe-vpc-block-public-access-options --region ap-southeast-1`. If `InternetGatewayBlockMode` is `block-ingress` or `block-bidirectional`, the PoC needs `vpcBpaExclusion: true` and `ExclusionsAllowed: allowed`. Get approval from the account's network-security owner first ([11-ingress-security.md](11-ingress-security.md#113-vpc-block-public-access)). |

## 6.2 Configure

Edit `infra/cdk.json` → `context.kiroInsights`:

| Key | Default | Change when |
|---|---|---|
| `kiroAccount` / `platformAccount` | `""` (current credentials) | Production with two accounts ([13-multi-account.md](13-multi-account.md)) |
| `kiroRegion` | `us-east-1` | Your Kiro profile is in eu-central-1 |
| `edgeTokenCheck` | `true` | Keep on. Rejects requests without a valid token at CloudFront. |
| `csvBackfill` | `true` | Keep on. Deploys the CSV bucket and the backfill Lambda ([12-csv-backfill.md](12-csv-backfill.md)). |
| `vpcBpaExclusion` | `true` | Creates an `allow-bidirectional` VPC BPA exclusion for the PoC VPC only. Set because the PoC account has `block-ingress` in ap-southeast-1. Set `false` in an account where BPA is `off` ([11-ingress-security.md](11-ingress-security.md#113-vpc-block-public-access)). |
| `platformRegion` | `ap-southeast-1` | You want OpenSearch elsewhere |
| `allowedCidrs` | `[]` | Restrict Dashboards to office/VPN IPs, e.g. `["203.0.113.0/24"]`. Login is required either way. |
| `alertEmail` | `""` | You want alert e-mails ([14-alerting-email.md](14-alerting-email.md)) |
| `opensearchInstanceType` / `opensearchDataNodes` / `opensearchVolumeGb` | `t3.medium.search` / 1 / 20 | Larger demo data |
| `collectorDesiredCount` | 1 | Use 2 for a more realistic demo of availability |
| `osiMinUnits` / `osiMaxUnits` | 1 / 2 | |
| `archiveRetentionDays` | 90 | |

## 6.3 Deploy

```bash
cd <repository-root>                      # the directory with scripts/ and infra/
export AWS_PROFILE=<profile-for-the-kiro-account>
aws sts get-caller-identity               # confirm the account

# optional, catches pipeline YAML errors before a 20-minute deploy
python3 scripts/kiro_poc.py validate-pipeline

./scripts/deploy.sh --bootstrap           # first time; later runs: ./scripts/deploy.sh
```

`deploy.sh` does the following:

1. Preflight: checks the tools, asks you to confirm the account, and reads the VPC BPA mode of the platform Region. It stops if BPA is on while `vpcBpaExclusion` is `false`; otherwise the deploy would fail 20 minutes in, at the CloudFront VPC origin.
2. `npm ci` and `cdk bootstrap` in both Regions (with `--bootstrap`).
3. `cdk deploy --all`. CDK asks you to approve IAM and security-group changes for each stack.
   - **KiroInsights-KiroSide** (us-east-1): KMS key, secrets `kiro-insights/otel-metrics` and `kiro-insights/otel-events` (placeholder values), CSV report bucket, CSV bridge Lambda.
   - **KiroInsights-Platform** (ap-southeast-1): VPC, VPC BPA exclusion (when `vpcBpaExclusion` is on), S3 archive, secrets, OpenSearch domain, OpenSearch Ingestion pipeline, ECS collector, internal ALB, CloudFront with the edge token check, SNS.
4. `kiro_poc.py bootstrap`: index templates, ISM policies and current indices **first**, then the pipeline role mapping (`kiro_ingest`, including the bulk permission), read-only user, SNS channel, 4 monitors, 5 dashboards, index-pattern field lists, Dashboards time zone UTC. It warns if an index was created without the templates.
5. `kiro_poc.py sync-kiro-secrets`: writes the CloudFront URL and the two bearer tokens into the Kiro secrets in us-east-1, and the tokens' SHA-256 digests into the CloudFront key value store.
6. `kiro_poc.py kiro-console`: prints the values for the Kiro console.

Steps 4–6 can be re-run on their own and are idempotent. All helper commands: [15-helper-commands.md](15-helper-commands.md).

Right after the deploy, the pipeline log shows `Failed to initialize OpenSearch sink ... cluster:monitor/state` warnings for a few minutes, until `bootstrap` maps the pipeline role. That is expected.

## 6.4 Smoke test with synthetic data

```bash
python3 scripts/kiro_poc.py simulate daily --days 14 --users 25      # 14 days of daily metrics
python3 scripts/kiro_poc.py simulate events --minutes 5 --rate 1      # 5 minutes of live events
python3 scripts/kiro_poc.py simulate csv --days 1 --users 25          # CSV backfill path (yesterday)
python3 scripts/kiro_poc.py verify
```

Expected `verify` result:

| Check | Expected |
|---|---|
| Endpoint | 401 without token, 200 with token, 403 or 404 for `GET /` |
| Pipeline and collector | pipeline `ACTIVE`, 1/1 tasks running, 0 DLQ objects |
| Data | documents in `kiro-daily-*`, `kiro-events-chat-*` and `kiro-events-tool-*`; days with data = 14 (15 with the CSV day); no mapping warning; CSV reports listed |
| `kiro-events-other-*` | **0 is normal.** It only receives records that are neither chat nor tool events, such as Kiro's Test connection record. |

Documents appear within about a minute of a simulation. If `verify` shows 0 or too few documents, run `python3 scripts/kiro_poc.py diagnose` and see [08-troubleshooting.md](08-troubleshooting.md#83-data-doesnt-reach-opensearch).

Open Dashboards (`DashboardsUrl` output). Sign in as `admin`; the password is in Secrets Manager, secret `kiro-insights/opensearch-admin` in the platform Region:

```bash
aws secretsmanager get-secret-value --region ap-southeast-1 --secret-id kiro-insights/opensearch-admin \
  --query SecretString --output text
```

Choose the **Global** tenant if asked. Open **Dashboards → Kiro - Executive summary**.

| Dashboard | Time range | Should show |
|---|---|---|
| Kiro - Executive summary | Last 30 days | Active users (up to 25), credits, messages, daily active users by client type, model mix |
| Kiro - Users and utilization | Last 30 days (the default "this month" may not cover all simulated days) | Users with credits, limit and active days; users with overage |
| Kiro - Models, tools and MCP | Last 30 days | Messages and credits by model; tools; MCP servers `jira` and `github`; agent modes |
| Kiro - Live activity | Last hour (default), refreshes every 30 s | Requests per minute, latency percentiles, tool outcomes. Run `simulate events` again if the last run is over an hour old. |
| Kiro - Data quality | Last 30 days | Days with data, documents per day, tool-call delay |

Screenshots of the expected result are in [images/](images/) and in the [README](../README.md#dashboards).

If widgets show errors after a fix, hard-reload the page (Cmd+Shift+R or Ctrl+Shift+R). Dashboards keeps index patterns in memory for the page session.

## 6.5 Connect Kiro

In the Kiro console (us-east-1): **Controls → your policy → Edit → Rules and settings → Privacy and telemetry → Kiro user activity reports**.

| Tab | Setting | Value |
|---|---|---|
| OpenTelemetry metrics | Connection | Turn on |
| | OpenTelemetry credentials | `MetricsSecretArn` output of KiroInsights-KiroSide |
| | Protocol | **HTTP/protobuf** (gRPC won't work through CloudFront VPC origins) |
| | Temporality | **Delta** |
| | Private connectivity | Public internet |
| OpenTelemetry real-time events | Connection | Turn on |
| | Event export credentials | `EventsSecretArn` output |
| | Private connectivity | Public internet |
| CSV report | CSV report settings | Turn on |
| | CSV destination | `CsvDestinationUri` output, `s3://<bucket>/kiro/` |

For each OpenTelemetry tab: **Save to draft → Test connection → Publish**. For the CSV tab: **Save to draft → Publish**. `python3 scripts/kiro_poc.py kiro-console` prints all values.

What to expect:

- **Test connection** sends one record. The events test should land in `kiro-events-other-*`; the metrics test may add a document to `kiro-daily-*`.
- **Real-time events** start with the next user activity after publishing.
- **Daily metrics** arrive at the next 00:30 UTC (07:30 in Hanoi) for the previous day.
- **CSV report** arrives at 02:00 UTC (09:00 in Hanoi). The bridge replays it within seconds and overwrites the same documents with the same values.
- Before going live, run `python3 scripts/kiro_poc.py delete-sim-data` so demo users don't mix with real ones.

## 6.6 Cost while running (rough, verify with the AWS Pricing Calculator)

The largest items are the OpenSearch Ingestion pipeline (1 OCU minimum, billed per hour) and the OpenSearch domain (1 × t3.medium.search). Fargate (0.5 vCPU ARM), the ALB, a public IPv4 address, CloudFront, Secrets Manager and KMS add a small amount. I have not checked current ap-southeast-1 prices; expect a total in the low hundreds of USD per month, dominated by the pipeline.

To save money between demos, stop the pipeline (`aws osis stop-pipeline --pipeline-name kiro-insights --region ap-southeast-1`, later `start-pipeline`). While it is stopped, Kiro deliveries fail. A daily export that fails all 3 attempts is lost from OTel, but the CSV report still fills that day once the pipeline runs again (`kiro_poc.py csv-backfill --date <day>`).

## 6.7 Tear down

### Steps

1. **Kiro console** (us-east-1): Controls → your policy → Edit → User activity report. Choose **Turn off** on all three tabs (OpenTelemetry metrics, OpenTelemetry real-time events, CSV report), then **Publish**. Kiro keeps the saved values but stops sending.
2. **Delete everything:**
   ```bash
   export AWS_PROFILE=<profile>                          # one account
   # or: export KIRO_AWS_PROFILE=... PLATFORM_AWS_PROFILE=...   (two accounts)
   ./scripts/destroy.sh
   ```
   The script deletes both stacks, then removes the leftovers listed below, then lists anything still tagged `project=kiro-insights`.
3. **Check again later** (KMS keys and deleted resources take a while): `./scripts/destroy.sh --check`
4. **Optional:** remove the CDK bootstrap stacks (see below).

### What gets deleted

| Removed by | Resources |
|---|---|
| `cdk destroy KiroInsights-Platform` | VPC and subnets, the VPC BPA exclusion (the account-level BPA setting is untouched and stays `block-ingress`), internal ALB, ECS cluster/service/task definition, CloudFront distribution, VPC origin, CloudFront Function and key value store, OpenSearch Ingestion pipeline, OpenSearch domain and all its data, S3 archive bucket and its objects, secrets (admin, viewer, collector tokens), SNS topic and its e-mail subscriptions, IAM roles, collector and pipeline log groups |
| `cdk destroy KiroInsights-KiroSide` | Kiro export secrets, CSV report bucket and its objects, CSV bridge Lambda and its log group. The KMS key is scheduled for deletion. |
| `destroy.sh` cleanup | Log groups that Lambda created on its own for the CDK helper functions (`/aws/lambda/KiroInsights-*`); any `kiro-insights/*` secret still scheduled for deletion (force-deleted, so the names can be reused at once) |

### What remains, and whether it matters

| Item | Why it remains | Action |
|---|---|---|
| KMS key `alias/kiro-insights-otel-export` | KMS always waits at least 7 days before deleting a key | None. It is deleted automatically after 7 days. |
| CDK bootstrap stacks `CDKToolkit` in both Regions, with their staging S3 bucket and ECR repository | Created by `deploy.sh --bootstrap`, shared by every CDK app in that account and Region. The bucket and repository are retained even when the stack is deleted. | Remove only if nothing else uses CDK there: empty and delete the `cdk-hnb659fds-assets-<account>-<region>` bucket, delete the `cdk-hnb659fds-container-assets-<account>-<region>` repository, then `aws cloudformation delete-stack --stack-name CDKToolkit --region <region>`. |
| Service-linked roles (OpenSearch, OpenSearch Ingestion, ECS, Elastic Load Balancing, CloudFront VPC origins) | AWS creates them on first use and shares them across the account | Leave them. They cost nothing; other workloads may use them. |
| Kiro Controls policy settings | Kiro keeps the saved secret ARNs and S3 URI when an export is turned off | None. Clear the fields if you want. |
| Local files | `infra/node_modules`, `infra/cdk.out` | Delete if you want |

### If a stack fails to delete

| Symptom | Fix |
|---|---|
| VPC or subnet `DELETE_FAILED` (dependency) | CloudFront's service-managed network interface for the VPC origin is released a few minutes after the VPC origin is deleted. Wait 10–15 minutes and run `./scripts/destroy.sh` again. |
| Distribution deletion takes a long time | Expected: CloudFront disables the distribution before deleting it (often 15+ minutes). |
| Bucket `DELETE_FAILED` (not empty) | The auto-delete helper failed. Empty the bucket (`aws s3 rm s3://<bucket> --recursive`, plus old versions if versioning was turned on by hand), then rerun. |
| `DELETE_FAILED` on anything else | Open the stack's **Events** tab, fix the named resource by hand, then rerun the script. |
