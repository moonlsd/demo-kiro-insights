#!/usr/bin/env bash
# Deploys the Kiro Insights PoC end to end.
#   ./scripts/deploy.sh               deploy (CDK already bootstrapped in both Regions)
#   ./scripts/deploy.sh --bootstrap   run "cdk bootstrap" in both Regions first
# Uses the AWS CLI credential chain (for example: export AWS_PROFILE=my-poc-account).
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

for bin in aws node npm python3; do
  command -v "$bin" >/dev/null || { echo "missing prerequisite: $bin" >&2; exit 1; }
done

read -r KIRO_REGION PLATFORM_REGION < <(python3 -c "
import json; c=json.load(open('infra/cdk.json'))['context']['kiroInsights']
print(c['kiroRegion'], c['platformRegion'])")
ACCOUNT="$(aws sts get-caller-identity --query Account --output text)"
echo "Account $ACCOUNT | Kiro Region $KIRO_REGION | platform Region $PLATFORM_REGION"
# Preflight: VPC Block Public Access in the platform Region blocks CloudFront VPC origins and the collector's egress.
BPA_MODE="$(aws ec2 describe-vpc-block-public-access-options --region "$PLATFORM_REGION" \
  --query VpcBlockPublicAccessOptions.InternetGatewayBlockMode --output text 2>/dev/null || echo unknown)"
BPA_EXCL="$(python3 -c "import json; print(json.load(open('infra/cdk.json'))['context']['kiroInsights'].get('vpcBpaExclusion', False))")"
echo "VPC Block Public Access in $PLATFORM_REGION: $BPA_MODE   (vpcBpaExclusion=$BPA_EXCL)"
if [[ "$BPA_MODE" == block-* && "$BPA_EXCL" != "True" ]]; then
  echo "VPC Block Public Access is on. The deploy would fail at the CloudFront VPC origin." >&2
  echo "See docs/08-troubleshooting.md, section 'VPC Block Public Access', before continuing." >&2
  exit 1
fi
read -r -p "Deploy the Kiro Insights PoC into this account? [y/N] " yn
[[ "$yn" == "y" || "$yn" == "Y" ]] || exit 1

cd infra
npm ci --no-audit --no-fund
if [[ "${1:-}" == "--bootstrap" ]]; then
  npx cdk bootstrap "aws://$ACCOUNT/$KIRO_REGION" "aws://$ACCOUNT/$PLATFORM_REGION"
fi
npx cdk deploy --all --require-approval broadening
cd "$ROOT"

python3 scripts/kiro_poc.py bootstrap
python3 scripts/kiro_poc.py sync-kiro-secrets
python3 scripts/kiro_poc.py kiro-console
echo "Next: python3 scripts/kiro_poc.py simulate daily --days 14 --users 25   (demo data)"
echo "      python3 scripts/kiro_poc.py simulate csv --days 1 --users 25     (CSV backfill path)"
echo "      python3 scripts/kiro_poc.py verify"
