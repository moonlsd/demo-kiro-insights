# 8. Troubleshooting

## 8.1 Where to start

1. `python3 scripts/kiro_poc.py verify`: end-to-end health check.
2. `python3 scripts/kiro_poc.py diagnose`: if data is missing; it follows the data from the pipeline to OpenSearch ([reading the output](15-helper-commands.md#155-reading-diagnose)).

| Where | Location (platform Region unless noted) |
|---|---|
| Collector log | CloudWatch Logs `/kiro-insights/collector` |
| Pipeline log | `/aws/vendedlogs/OpenSearchIngestion/kiro-insights/audit-logs` |
| CSV bridge log | `/kiro-insights/csv-bridge` (Kiro account, us-east-1) |
| Raw input | `s3://<ArchiveBucket>/raw/` |
| Rejected documents | `s3://<ArchiveBucket>/dlq/` |
| Stack failures | `aws cloudformation describe-stack-events --stack-name <stack> --region <region> --query "StackEvents[?ResourceStatus=='CREATE_FAILED'].[LogicalResourceId,ResourceStatusReason]" --output table` |

## 8.2 Deploy

| Symptom | Cause | Fix |
|---|---|---|
| `validate-pipeline`: `"otlp.traces_path" is a required parameter` | OpenSearch Ingestion requires all three paths on an `otlp` source | Fixed: `traces_path` is in the pipeline YAML (unused) |
| `validate-pipeline`: `"opensearch.hosts" ... does not conform to the standard regex pattern` | The pre-deploy placeholder endpoint didn't match the AWS format | Fixed in `kiro_poc.py`. The real deploy uses the generated endpoint. |
| `cdk deploy` fails on the pipeline with a configuration error | A processor option not supported by OpenSearch Ingestion | `validate-pipeline`, adjust `pipeline/kiro-insights-pipeline.yaml`, redeploy |
| `Edge/Origin1/VpcOrigin` CREATE_FAILED: `You can't update an endpoint group that has endpoints in a subnet with Block Public Access enabled` | VPC Block Public Access is on in the platform Region | [VPC Block Public Access](#vpc-block-public-access) below. `deploy.sh` now stops before deploying in this case. |
| OpenSearch domain creation fails on the instance type | Some small instance types lack required features | `opensearchInstanceType: m7g.large.search` in `infra/cdk.json` |
| `cdk synth` warns about `${env:...}` (E1029) | The collector config is passed as an environment variable | Expected. CloudFormation passes the text through unchanged. |
| Redeploy fails: secret already exists or is scheduled for deletion | Secrets Manager recovery window after a rollback or destroy | Force-delete (commands in [VPC Block Public Access](#vpc-block-public-access), step 2), or run `./scripts/destroy.sh` |
| Pipeline log right after deploy: `Failed to initialize OpenSearch sink ... no permissions for [cluster:monitor/state]` | The pipeline starts before `bootstrap` maps its role | Expected for a few minutes. The sinks retry until the mapping exists. |

## 8.3 Data doesn't reach OpenSearch

| Symptom | Cause | Fix |
|---|---|---|
| Every request returns CloudFront 503, header `x-cache: FunctionExecutionError from cloudfront` | The edge function used JavaScript the CloudFront Functions 2.0 runtime doesn't support (`for...of`) | Fixed in `edge/edge-auth.js`; `local/test-edge-auth.cjs` now checks the syntax. Redeploy `KiroInsights-Platform`. To isolate, set `edgeTokenCheck: false` and redeploy. |
| `verify`: no-token request isn't 401 | CloudFront still deploying, or the ALB rule is missing | Wait for CloudFront; check the ALB listener rule |
| `verify`: request **with** token returns 401 | Edge key value store not filled, or tokens changed without a sync | `kiro_poc.py sync-kiro-secrets` |
| `verify`: request with token returns 502/503/504 (no `FunctionExecutionError`) | Collector tasks not healthy | ECS service events and the collector log. Pulling the image from ghcr.io needs the task's public IP and, under VPC BPA, the exclusion. |
| Collector log: `403` / `AccessDenied` from OSIS | Task role lacks `osis:Ingest`, or wrong Region | Task role policy; `AWS_REGION` in the task definition |
| Simulations return 200, `raw/` has objects, DLQ empty, all `kiro-*` indices at 0. Pipeline log: `Bulk Operation Failed ... no permissions for [indices:data/write/bulk]` | The `kiro_ingest` role had only `cluster_all`, which covers `cluster:*` actions. OpenSearch checks `_bulk` as the cluster-level action `indices:data/write/bulk`. | Fixed in `bootstrap` (adds `cluster_composite_ops` and `indices:data/write/bulk*`). Run `bootstrap`. `diagnose` section 3 shows the permissions. |
| After that fix, one index type (for example daily) stays at 0. `diagnose`: `<sub-pipeline>.opensearch.recordsIn` unchanged, `BlockingBuffer` growing, the last bulk error is old with a high retry number | That sink is waiting in an exponential retry backoff on the batch that failed earlier; everything behind it waits | `cd infra && npx cdk deploy KiroInsights-Platform` (applies `max_retries: 16` and replaces the pipeline workers), or `kiro_poc.py restart-pipeline`. Then re-send the data. With `max_retries`, a failing batch now goes to the DLQ instead of blocking. |
| Documents in `dlq/` | OpenSearch rejected them, for example a mapping conflict | `diagnose` prints the first DLQ record and its error. Fix the template, then replay from `raw/`. |
| `kiro-events-other-*` has 0 documents | Normal | Only records that are neither chat nor tool events (for example Kiro's Test connection) go there |
| Pipeline log: `Unauthenticated request: Missing Authentication Token` (401) | Unsigned requests to the public pipeline endpoint, probably internet scanners | Harmless. Production attaches the pipeline to a VPC. |
| Daily data missing for a day | Kiro's OTel export failed 3 times, or the pipeline was stopped at 00:30 UTC | The CSV report fills it: `kiro_poc.py csv-backfill --date <day>` |

## 8.4 Dashboards

| Symptom | Cause | Fix |
|---|---|---|
| Widgets show `Could not locate that index-pattern-field (id: …)` | Imported index patterns have no field list | `kiro_poc.py refresh-index-patterns` (also run by `bootstrap`), or Dashboards Management → Index patterns → Refresh field list. Then hard-reload. |
| Same error on one dashboard only, after the refresh | The browser still has the old index pattern in memory | Hard-reload (Cmd+Shift+R) or open in a new tab |
| `Saved field "user_id" is invalid for use with the "Unique Count" aggregation` (or `"model_name"` with `"Terms"`) | The index was created with dynamic mappings (`text` fields) instead of the template. On the first deploy, the pipeline created the monthly events indices before `bootstrap` applied the templates. Signs: index yellow on a one-node domain, many `.keyword` fields. | `bootstrap` now applies templates first and warns about such indices (so does `verify`). Fix: `kiro_poc.py recreate-indices <index> …` (deletes their documents), then re-send the data. |
| "No results" | Time range, or the simulated days are outside it | Use "Last 30 days"; Live activity shows only the last hour |
| Viewer sees no dashboards | Not in the Global tenant | Switch tenant to Global |

## 8.5 Kiro connection and CSV backfill

| Symptom | Cause | Fix |
|---|---|---|
| Kiro **Test connection** fails | Secret still has the placeholder; wrong protocol; KMS or secret policy | `sync-kiro-secrets`; HTTP/protobuf; check the `q.amazonaws.com` statements on the key and secrets |
| Real-time events stop | Kiro pauses a profile for about 5 minutes after 5 configuration failures (4xx) | Fix the cause (token, path); events resume by themselves |
| No CSV files in the bucket | CSV export not published, wrong destination, or bucket policy | Destination `s3://<bucket>/kiro/`; the policy allows `q.amazonaws.com` for this account and Region only |
| CSV files arrive, no new daily documents | Bridge error | Bridge log; after fixing, `csv-backfill --date <day>` |
| Bridge log: `collector rejected request: HTTP 401` | Kiro metrics secret still has the placeholder | `sync-kiro-secrets` |

## VPC Block Public Access

Check the setting in the platform Region:

```bash
aws ec2 describe-vpc-block-public-access-options --region ap-southeast-1
```

| Field | Meaning |
|---|---|
| `InternetGatewayBlockMode` | `off`: not the cause. `block-bidirectional` or `block-ingress`: the deploy fails at the VPC origin. |
| `ExclusionsAllowed` | `allowed`: the PoC can exclude its own VPC. `not-allowed`: exclusions are blocked, usually by an AWS Organizations declarative policy. |
| `ManagedBy` | `account` or `declarative-policy`. With a declarative policy, only the organization's administrators can change it. |

**If exclusions are allowed** (the case for the PoC account: `block-ingress`, `ManagedBy: account`, `ExclusionsAllowed: allowed`): get approval from whoever owns the account's network security, then set `"vpcBpaExclusion": true` in `infra/cdk.json`. This is already set in this repository. The stack creates an `allow-bidirectional` exclusion for the PoC VPC only; the account-wide setting stays as it is. The exclusion is deleted with the stack. Design details: [11-ingress-security.md](11-ingress-security.md#113-vpc-block-public-access).

**If exclusions are not allowed:** ask the organization administrators for an exclusion for the PoC VPC, or deploy into an account or Region where VPC BPA is off.

**Before redeploying after the failure:**

1. Wait for `KiroInsights-Platform` to reach `ROLLBACK_COMPLETE`, then delete it:
   `aws cloudformation delete-stack --stack-name KiroInsights-Platform --region ap-southeast-1`
2. Force-delete the platform secrets that the rollback scheduled for deletion, so their names can be reused:
   ```bash
   for s in $(aws secretsmanager list-secrets --region ap-southeast-1 --include-planned-deletion \
       --filters Key=name,Values=kiro-insights/ --query 'SecretList[?DeletedDate!=null].ARN' --output text); do
     aws secretsmanager delete-secret --region ap-southeast-1 --secret-id "$s" --force-delete-without-recovery
   done
   ```
3. Run `./scripts/deploy.sh` (no `--bootstrap` needed).

## Useful commands

```bash
# Collector logs, last 30 minutes
aws logs tail /kiro-insights/collector --since 30m --region ap-southeast-1

# Pipeline status, and its log
aws osis get-pipeline --pipeline-name kiro-insights --region ap-southeast-1 --query Pipeline.Status
aws logs tail /aws/vendedlogs/OpenSearchIngestion/kiro-insights/audit-logs --since 30m --region ap-southeast-1

# Collector target health behind the ALB
aws elbv2 describe-target-health --region ap-southeast-1 --target-group-arn \
  "$(aws elbv2 describe-target-groups --region ap-southeast-1 --query "TargetGroups[?Port==\`4318\`].TargetGroupArn" --output text)"

# Restart the collector (for example after rotating tokens)
aws ecs update-service --cluster <ClusterName> --service <ServiceName> --force-new-deployment --region ap-southeast-1
```

All helper commands: [15-helper-commands.md](15-helper-commands.md).

## Rotating the bearer tokens

Do this outside 00:30–02:30 UTC so the daily export and the CSV replay are not affected.

1. Put a new value (automatic rotation is not configured): `aws secretsmanager put-secret-value --secret-id kiro-insights/collector-token-metrics --secret-string "$(openssl rand -hex 24)" --region ap-southeast-1`. Do the same for `-events`.
2. `python3 scripts/kiro_poc.py sync-kiro-secrets`. This updates the Kiro secrets and the edge digests.
3. Restart the collector (command above).

Between steps 2 and 3, the collector still has the old tokens and rejects Kiro's new ones, so real-time events in those few minutes are lost. For overlapping rotation in production, see [09-production-hardening.md](09-production-hardening.md).
