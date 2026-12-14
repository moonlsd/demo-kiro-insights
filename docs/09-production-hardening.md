# 9. From PoC to production

| Area | PoC | Production |
|---|---|---|
| Accounts | One account | Kiro account (key, secrets, CSV bucket, bridge) and observability account (everything else) ([13-multi-account.md](13-multi-account.md)) |
| Ingress | CloudFront + VPC origin + edge token check, public internet from Kiro | **AWS PrivateLink** (default), with the domain, certificate and endpoint service provided by the customer ([11-ingress-security.md](11-ingress-security.md#112-private-connectivity-aws-privatelink-default-production-option)). If public ingress stays, add AWS WAF on CloudFront. |
| TLS to collector | CloudFront → ALB over HTTP inside AWS | HTTPS listener with an ACM certificate, or PrivateLink end to end |
| Collector | 1 task | ≥ 2 tasks across AZs, CPU-based auto scaling, pinned image digest, staged config rollout |
| Tokens | Two tokens; rotation has a short gap | A third token slot in the collector `tokens:` list and the edge store, so old and new tokens overlap; Secrets Manager rotation with a Lambda that runs the sync |
| Ingestion | 1–2 OCU, no persistent buffer | Persistent buffering, min 2 OCU, CloudWatch alarms on sink errors and DLQ writes |
| OpenSearch | 1 × t3.medium, public endpoint, internal users | VPC-only domain, 3 data nodes over 3 AZs, 3 dedicated manager nodes, SAML through IAM Identity Center, audit logs |
| Access | `admin`, `kiro-viewer` | Identity Center groups → `kiro_admin`, `kiro_viewer`; least-privilege `kiro_ingest` instead of `cluster_all` |
| Retention | Events 90 d, daily 800 d, archive 90 d | Per policy; S3 Object Lock if required; monthly rollups with index transforms |
| Alerts | SNS e-mail | SNS → chat/incident tool; pipeline and ECS alarms in CloudWatch |
| IaC | One CDK app, scripts for OpenSearch config | Pipeline (CI/CD), saved objects and monitors in Git, environment promotion |
| Gap fill | CSV report + bridge Lambda | Same, plus an alarm on bridge errors and a DLQ for the S3 trigger |
| VPC Block Public Access | `allow-bidirectional` exclusion for the PoC VPC | No exclusion: PrivateLink for inbound, private subnets with a NAT gateway or VPC interface endpoints for outbound ([11-ingress-security.md](11-ingress-security.md#production-no-exclusion-needed)) |
| Identity masking, IdP enrichment | Out of scope | Customer responsibility ([05-transformer.md](05-transformer.md#55-user-identity-what-is-in-scope)) |
| Idle licences | Not covered | Add CUR or the Kiro subscription CSV |
