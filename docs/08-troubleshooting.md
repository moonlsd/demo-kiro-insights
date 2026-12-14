# 8. Troubleshooting

Start with `python3 scripts/kiro_poc.py verify`. Logs:

- Collector: CloudWatch Logs `/kiro-insights/collector` (platform Region)
- Ingestion pipeline: `/aws/vendedlogs/OpenSearchIngestion/kiro-insights/audit-logs`
- Failed documents: `s3://<ArchiveBucket>/dlq/…`; raw input: `s3://<ArchiveBucket>/raw/…`

| Symptom | Likely cause | Fix |
|---|---|---|
| OpenSearch domain creation fails on the instance type (encryption or fine-grained access control not supported) | Some small instance types lack required features | Set `opensearchInstanceType` to `m7g.large.search` in `infra/cdk.json` and redeploy |
| `validate-pipeline`: `"otlp.traces_path" is a required parameter` | OpenSearch Ingestion requires all three paths on an `otlp` source | Fixed in `pipeline/kiro-insights-pipeline.yaml` (`traces_path` added, unused) |
| `validate-pipeline`: `"opensearch.hosts" ... does not conform to the standard regex pattern` | Before the first deploy the script validates with a placeholder domain endpoint, which must match the AWS endpoint format | Fixed in `scripts/kiro_poc.py`. The real deploy uses the domain's generated endpoint, which always matches. |
| `Edge/Origin1/VpcOrigin` CREATE_FAILED: `You can't update an endpoint group that has endpoints in a subnet with Block Public Access enabled` | **VPC Block Public Access** is on in the platform Region. It blocks CloudFront VPC origins and the collector's outbound internet traffic. | See [VPC Block Public Access](#vpc-block-public-access) below |
| `cdk deploy` fails on the OSIS pipeline with a configuration error | A processor option not supported by the OpenSearch Ingestion version | Run `kiro_poc.py validate-pipeline`, adjust `pipeline/kiro-insights-pipeline.yaml`, redeploy |
| `cdk synth` prints warnings about `${env:...}` (E1029) | The collector config is passed as an environment variable and contains collector placeholders | Expected; CloudFormation passes the text through unchanged |
| Kiro **Test connection** fails | Secret still has the placeholder; wrong protocol; KMS/secret policy | Run `sync-kiro-secrets`; choose HTTP/protobuf; check `q.amazonaws.com` statements on the key and secrets |
| `verify`: no-token request isn't 401 | CloudFront or ALB rule not deployed yet | Wait for CloudFront to finish deploying; check the ALB listener rule |
| `verify`: request **with** token returns 401 | Edge key value store not filled, or tokens changed without a sync | `python3 scripts/kiro_poc.py sync-kiro-secrets` (updates the Kiro secrets and the edge digests) |
| `verify`: request with token returns 502/503/504 | Collector tasks not healthy | ECS service events; collector log; image pull from ghcr.io needs the task's public IP |
| CSV files arrive, no new daily documents | Bridge error | Logs `/kiro-insights/csv-bridge` in the Kiro account; run `csv-backfill --date <day>` after fixing |
| Bridge log: `collector rejected request: HTTP 401` | Kiro metrics secret still has the placeholder | `sync-kiro-secrets` |
| No CSV files in the bucket | CSV export not published, wrong destination, or bucket policy | Destination must be `s3://<bucket>/kiro/`; the bucket policy allows `q.amazonaws.com` only for this account and Region |
| Collector log: `403` / `AccessDenied` from OSIS | Task role lacks `osis:Ingest`, or wrong Region | Check the task role policy and `AWS_REGION` |
| Pipeline log: `403` from OpenSearch / `no permissions` | Pipeline role not mapped in fine-grained access control | Re-run `kiro_poc.py bootstrap` (maps the role to `kiro_ingest`) |
| Documents in `dlq/` | Mapping conflict (for example a text value in a numeric field) | Read the DLQ object; fix the index template; replay from `raw/` |
| Dashboards show "No results" | Time range or time zone; index pattern fields not loaded | Widen the range; Dashboards Management → Index patterns → refresh fields |
| Daily data missing for a day | Kiro export failed 3 times, or the pipeline was stopped at 00:30 UTC | Can't be resent by Kiro. Optional: keep the CSV export on and load that day from S3. |
| Viewer sees no dashboards | Not in the Global tenant | Switch tenant to Global |
| Real-time events stop | Kiro pauses a profile for ~5 minutes after 5 configuration failures (4xx) | Fix the cause (token, path); events resume automatically |
| Redeploy fails: secret already exists / scheduled for deletion | Secrets Manager recovery window | `aws secretsmanager delete-secret --force-delete-without-recovery --secret-id <name>` |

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

# Pipeline status
aws osis get-pipeline --pipeline-name kiro-insights --region ap-southeast-1 --query Pipeline.Status

# Restart the collector (for example after rotating tokens)
aws ecs update-service --cluster <ClusterName> --service <ServiceName> --force-new-deployment --region ap-southeast-1
```

## Rotating the bearer tokens

Do this outside 00:30–02:30 UTC so the daily export and the CSV replay are not affected.

1. Put a new value (automatic rotation is not configured): `aws secretsmanager put-secret-value --secret-id kiro-insights/collector-token-metrics --secret-string "$(openssl rand -hex 24)" --region ap-southeast-1`. Do the same for `-events`.
2. `python3 scripts/kiro_poc.py sync-kiro-secrets`. This updates the Kiro secrets and the edge digests.
3. Restart the collector (command above).

Between steps 2 and 3, the collector still has the old tokens and rejects Kiro's new ones, so real-time events in those few minutes are lost. For overlapping rotation in production, see [09-production-hardening.md](09-production-hardening.md).
