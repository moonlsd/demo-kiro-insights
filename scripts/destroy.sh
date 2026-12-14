#!/usr/bin/env bash
# Removes every resource of the Kiro Insights PoC.
#
#   ./scripts/destroy.sh                 delete both stacks, then clean up leftovers
#   ./scripts/destroy.sh --check         only list what is left (no changes)
#
# Single account: uses the AWS CLI credential chain (AWS_PROFILE ...).
# Two accounts:   set KIRO_AWS_PROFILE and PLATFORM_AWS_PROFILE.
#
# Turn off all three exports in the Kiro console FIRST (OpenTelemetry metrics, OpenTelemetry real-time
# events, CSV report) and publish. Otherwise Kiro keeps sending to an endpoint and a bucket that no longer exist.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

read -r KIRO_REGION PLATFORM_REGION < <(python3 -c "
import json; c=json.load(open('infra/cdk.json'))['context']['kiroInsights']
print(c['kiroRegion'], c['platformRegion'])")
KP=(); PP=()
[[ -n "${KIRO_AWS_PROFILE:-}" ]] && KP=(--profile "$KIRO_AWS_PROFILE")
[[ -n "${PLATFORM_AWS_PROFILE:-}" ]] && PP=(--profile "$PLATFORM_AWS_PROFILE")
kiro_aws()     { aws "$@" --region "$KIRO_REGION" ${KP[@]+"${KP[@]}"}; }
platform_aws() { aws "$@" --region "$PLATFORM_REGION" ${PP[@]+"${PP[@]}"}; }

check() {
  echo
  echo "== Remaining Kiro Insights resources =="
  for side in kiro platform; do
    if [[ $side == kiro ]]; then run=kiro_aws; region=$KIRO_REGION; else run=platform_aws; region=$PLATFORM_REGION; fi
    echo "-- $side ($region)"
    $run cloudformation describe-stacks --query "Stacks[?starts_with(StackName,'KiroInsights-')].[StackName,StackStatus]" --output text 2>/dev/null || true
    $run resourcegroupstaggingapi get-resources --tag-filters Key=project,Values=kiro-insights \
      --query 'ResourceTagMappingList[].ResourceARN' --output text 2>/dev/null | tr '\t' '\n' | sed '/^$/d;s/^/  tagged: /' || true
    $run secretsmanager list-secrets --include-planned-deletion --filters Key=name,Values=kiro-insights/ \
      --query 'SecretList[].[Name,DeletedDate]' --output text 2>/dev/null | sed 's/^/  secret: /' || true
    $run logs describe-log-groups --query "logGroups[?contains(logGroupName,'KiroInsights-') || contains(logGroupName,'kiro-insights')].logGroupName" \
      --output text 2>/dev/null | tr '\t' '\n' | sed '/^$/d;s/^/  log group: /' || true
    $run kms list-aliases --query "Aliases[?starts_with(AliasName,'alias/kiro-insights')].AliasName" --output text 2>/dev/null | sed '/^$/d;s/^/  kms alias: /' || true
  done
  echo
  echo "Notes: KMS keys stay in 'PendingDeletion' for 7 days and then disappear on their own."
  echo "       The tagging API can list just-deleted resources for a few minutes."
}

if [[ "${1:-}" == "--check" ]]; then check; exit 0; fi

echo "Kiro Region: $KIRO_REGION   platform Region: $PLATFORM_REGION"
echo "Step 0: in the Kiro console, turn off OpenTelemetry metrics, OpenTelemetry real-time events and the CSV report, then publish."
read -r -p "All three exports are off, and you want to delete ALL Kiro Insights resources and data? [y/N] " yn
[[ "$yn" == "y" || "$yn" == "Y" ]] || exit 1

cd "$ROOT/infra"
[[ -d node_modules ]] || npm ci --no-audit --no-fund

# 1. Stacks. No cross-stack references, so the order doesn't matter. Each takes 15-30 minutes
#    (OpenSearch domain, CloudFront distribution and VPC origin are the slow parts).
echo "== Deleting KiroInsights-Platform ($PLATFORM_REGION)"
npx cdk destroy KiroInsights-Platform --force ${PP[@]+"${PP[@]}"}
echo "== Deleting KiroInsights-KiroSide ($KIRO_REGION)"
npx cdk destroy KiroInsights-KiroSide --force ${KP[@]+"${KP[@]}"}
cd "$ROOT"

# 2. Leftovers that CloudFormation doesn't delete.
echo "== Cleaning up leftovers"
# Log groups that Lambda created on its own for CDK helper functions (custom resources).
for side in kiro platform; do
  run=${side}_aws
  for lg in $($run logs describe-log-groups --log-group-name-prefix /aws/lambda/KiroInsights- \
                --query 'logGroups[].logGroupName' --output text 2>/dev/null); do
    echo "  delete log group $lg"; $run logs delete-log-group --log-group-name "$lg"
  done
done
# Secrets still scheduled for deletion: delete now, so the names can be reused at once.
for side in kiro platform; do
  run=${side}_aws
  for s in $($run secretsmanager list-secrets --include-planned-deletion --filters Key=name,Values=kiro-insights/ \
               --query 'SecretList[].ARN' --output text 2>/dev/null); do
    echo "  force-delete secret $s"; $run secretsmanager delete-secret --secret-id "$s" --force-delete-without-recovery >/dev/null
  done
done

check
echo
echo "Optional: the CDK bootstrap stacks (CDKToolkit) in $KIRO_REGION and $PLATFORM_REGION were created by"
echo "'deploy.sh --bootstrap'. Remove them only if no other CDK app uses these Regions; see docs/06-deployment-guide.md#67-tear-down."
