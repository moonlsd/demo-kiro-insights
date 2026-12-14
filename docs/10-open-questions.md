# 10. Decisions

| # | Question | Decision | Where it is reflected |
|---|---|---|---|
| Q1 | Same AWS account for Kiro profile and platform? | PoC: same account. Production: may be different. | `kiroAccount` / `platformAccount` in `infra/cdk.json`; `KIRO_AWS_PROFILE` / `PLATFORM_AWS_PROFILE`; [13-multi-account.md](13-multi-account.md) |
| Q2 | Usage data stored in ap-southeast-1? | Yes | `platformRegion` |
| Q3 | Masking or pseudonymizing user identities; enriching users from an external IdP | **Out of scope.** Customer responsibility. Identities are stored as Kiro sends them. | [05-transformer.md](05-transformer.md#55-user-identity-what-is-in-scope) |
| Q4 | Ingress | PoC: public CloudFront path with edge token check. Production default: **AWS PrivateLink**. | [11-ingress-security.md](11-ingress-security.md) |
| Q5 | Restrict Dashboards to office/VPN IPs? | Not for the PoC | `allowedCidrs: []` |
| Q6 | Custom domain for the collector? | Not for the PoC | `*.cloudfront.net` |
| Q7 | Keep the CSV export as backfill? | **Yes, required** | CSV bucket + bridge (`csvBackfill`); [12-csv-backfill.md](12-csv-backfill.md) |
| Q8 | Alert recipients and working hours? | Not configured; e-mail setup documented | [14-alerting-email.md](14-alerting-email.md) |
| Q9 | Retention | Defaults: events 90 d, daily 800 d, raw archive 90 d | `opensearch/ism/*.json`, `archiveRetentionDays` |
| Q10 | Simulation size | 25 users | simulator default |
| O1 | Domain and PrivateLink for production | The customer provides or provisions the domain, DNS records, certificate and endpoint service. The PoC documents the guideline only. | [11-ingress-security.md](11-ingress-security.md#customer-provided-prerequisites) |
| O2 | Pseudonymization | Removed; out of scope (see Q3) | |
| Q11 | VPC Block Public Access is `block-ingress` in ap-southeast-1 (account-managed, exclusions allowed) | Approved: `allow-bidirectional` exclusion for the PoC VPC only. Production uses no exclusion. | `vpcBpaExclusion: true`; [11-ingress-security.md](11-ingress-security.md#113-vpc-block-public-access) |

No open questions remain for the PoC.
