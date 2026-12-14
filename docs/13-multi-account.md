# 13. Multi-account deployment (production)

The PoC deploys both stacks into one account. In production, split them by responsibility:

| Account | Stack | Resources | Why there |
|---|---|---|---|
| **Kiro profile account** (us-east-1) | `KiroInsights-KiroSide` | KMS key, secrets `kiro-insights/otel-metrics` and `-events`, CSV report bucket, CSV bridge Lambda | Kiro requires the key, the secrets and the CSV bucket in the profile's account and Region |
| **Observability account** (ap-southeast-1) | `KiroInsights-Platform` | CloudFront (PoC) or PrivateLink endpoint service (production), load balancer, collector, OpenSearch Ingestion, OpenSearch, archive, alerts, collector tokens | Data owners and dashboard users work here; no access to the Kiro account is needed |

## 13.1 Why no cross-account IAM is needed

- Kiro → collector, and the CSV bridge → collector, are HTTPS calls authenticated with the bearer token. No IAM trust between the accounts is involved.
- The collector, the pipeline and OpenSearch are all in the observability account.
- The only cross-account step is copying the endpoint and the tokens into the Kiro secrets. `sync-kiro-secrets` does this with two sets of credentials, or a Kiro-account administrator can paste the values.

## 13.2 Deploy

```bash
# infra/cdk.json -> kiroInsights
#   "kiroAccount": "111111111111", "platformAccount": "222222222222"

cd infra
npx cdk bootstrap aws://111111111111/us-east-1      --profile kiro-admin
npx cdk bootstrap aws://222222222222/ap-southeast-1 --profile obs-admin
npx cdk deploy KiroInsights-Platform --profile obs-admin
npx cdk deploy KiroInsights-KiroSide --profile kiro-admin
cd ..

export KIRO_AWS_PROFILE=kiro-admin PLATFORM_AWS_PROFILE=obs-admin
python3 scripts/kiro_poc.py bootstrap            # uses PLATFORM_AWS_PROFILE
python3 scripts/kiro_poc.py sync-kiro-secrets    # reads tokens (platform), writes Kiro secrets (kiro)
python3 scripts/kiro_poc.py kiro-console
```

`scripts/deploy.sh` assumes one account. Use the commands above for two.

## 13.3 Considerations

| Topic | Recommendation |
|---|---|
| Token handover | Prefer `sync-kiro-secrets` run by an automation role that can read the two token secrets (platform) and put values into the two Kiro secrets (Kiro account), rather than people copying tokens. |
| Several Kiro accounts | Deploy `KiroInsights-KiroSide` in each Kiro account. All send to the same collector. `profile_id` and `account_id` tell them apart. Use one token pair per account so each can be revoked separately (add the tokens to the collector `tokens:` list and to the edge store). |
| Private connectivity | The customer provisions the endpoint service in the observability account and allows Kiro's account (`615299732016`). The CSV bridge moves to the observability account and reads the Kiro CSV bucket cross-account ([11-ingress-security.md](11-ingress-security.md#csv-backfill-under-privatelink)). |
| Access to the CSV bucket | It holds raw usage data with user IDs and emails. Restrict it to the bridge and to administrators. |
| Organizations | Use an SCP to stop people in the Kiro account changing the Kiro secrets and KMS key outside the pipeline. |
