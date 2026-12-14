# 11. Ingress security and private connectivity

## 11.1 How the CloudFront endpoint accepts only Kiro's traffic

The CloudFront URL is public, and Kiro sends over the public internet. Kiro does not publish source IP addresses or sign its requests, so nothing on the network path can prove that a request comes from Kiro. What the design does prove is that the caller **holds one of the two bearer tokens that only Kiro can read**. Those tokens exist in only two places:

- Secrets Manager in your accounts, encrypted with a customer managed KMS key.
- Kiro's service, which reads the Kiro-side secrets as `q.amazonaws.com` when it sends.

Requests are checked in these layers:

| # | Layer | Check | Rejected requests |
|---|---|---|---|
| 1 | **CloudFront Function** (`edge/edge-auth.js`, viewer request) | Only `POST /v1/metrics` or `POST /v1/logs`. The SHA-256 of the `Authorization: Bearer` value must match a digest in the CloudFront key value store. The store holds digests only, never the tokens. | 404 or 401 at the edge. The origin never sees them. |
| 2 | **VPC origin** | The ALB is internal, with no public IP or DNS. Its security group accepts only CloudFront's origin-facing prefix list, and the VPC origin belongs to this distribution in your account. | Not reachable from the internet |
| 3 | **ALB listener rule** | Only `POST` on the two OTLP paths | 404 |
| 4 | **Collector** | `bearertokenauth` checks the token a second time. `filter/kiro_only` drops data whose `service.name` isn't `kiro-enterprise`. | 401, or the data is dropped |
| 5 | **OpenSearch Ingestion** | Accepts only SigV4 requests from the collector task role (`osis:Ingest`) | 403 |

Remaining risks and how to handle them:

| Risk | Mitigation |
|---|---|
| Token leak | Rotate the token ([08-troubleshooting.md](08-troubleshooting.md#rotating-the-bearer-tokens)). In the PoC, rotation rejects real-time events for a few minutes. For production, add a third token slot to the collector `tokens:` list and the edge store, so old and new tokens overlap. |
| Flooding the public URL | Requests without a valid token are dropped at the edge (CloudFront Function cost only). For production, add an **AWS WAF** web ACL on the distribution with a rate-based rule, the IP reputation managed rule group, and a body-size rule. WAF for CloudFront must be created in us-east-1 in the platform account. |
| Allowlisting Kiro's source IPs | Not recommended. Kiro doesn't document its egress addresses, and an allowlist would break silently if they change. |

Set `edgeTokenCheck` to `false` in `infra/cdk.json` to drop layer 1. Layers 2–5 stay.

## 11.2 Private connectivity: AWS PrivateLink (default production option)

When traffic must not cross the public internet, the default design is **AWS PrivateLink**, with the collector and all data staying in ap-southeast-1. The PoC keeps the public CloudFront path because PrivateLink needs a domain and DNS records that the customer owns.

**Responsibility.** In production the customer provides or provisions the domain, the DNS records, the certificate and the PrivateLink endpoint service. The rest of this section is the guideline for doing that.

### Target architecture

```mermaid
flowchart TB
    subgraph kiro["Kiro (us-east-1, account 615299732016)"]
        VPCE["Interface VPC endpoint<br/>in Kiro's VPC, created by Kiro"]
    end
    subgraph plat["Platform account (ap-southeast-1)"]
        SVC["VPC endpoint service<br/>private DNS name: kiro-otel.#lt;customer-domain#gt;, verified with a TXT record<br/>allowed principal: arn:aws:iam::615299732016:root<br/>supported Regions: us-east-1"]
        NLB["Internal NLB :443<br/>TLS listener, public ACM certificate for kiro-otel.#lt;customer-domain#gt;"]
        TG["Target group: collector tasks<br/>TCP 4318, health check HTTP :13133 /"]
        COL["Collector (unchanged)"]
        OSI["OpenSearch Ingestion"]
        OS["OpenSearch"]
    end
    VPCE -- "PrivateLink, cross-Region" --> SVC
    SVC --> NLB --> TG --> COL --> OSI --> OS
```

### What changes compared with the PoC

| Component | PoC | PrivateLink |
|---|---|---|
| Entry point | CloudFront + VPC origin + CloudFront Function | VPC endpoint service on an internal NLB |
| Load balancer | Internal ALB, HTTP :80 | Internal NLB, TLS :443 (terminates TLS, forwards to 4318) |
| Hostname and certificate | `*.cloudfront.net` (AWS-managed) | `kiro-otel.<customer-domain>`, public ACM certificate |
| Token check | Edge function and collector | Collector only. Still required: Kiro sends for many customers from one account, so the private path alone doesn't identify your profile. |
| Kiro secrets | `OTEL_EXPORTER_OTLP_ENDPOINT = https://dxxxx.cloudfront.net` | `OTEL_EXPORTER_OTLP_ENDPOINT = https://kiro-otel.<customer-domain>` |
| Kiro console | Private connectivity: Public internet | Private connectivity: **AWS PrivateLink**, endpoint service name, endpoint service Region `ap-southeast-1` |
| CSV bridge | Lambda in the Kiro account posts to CloudFront | Pull-based bridge in the platform account (see below) |
| VPC Block Public Access | `allow-bidirectional` exclusion for the PoC VPC | No exclusion. Collector in private subnets with a NAT gateway or VPC endpoints ([11.3](#113-vpc-block-public-access)). |
| Collector, pipeline, OpenSearch, dashboards | | Unchanged |

### Customer-provided prerequisites

| # | Item | Notes |
|---|---|---|
| 1 | A DNS name in a domain the customer owns, for example `kiro-otel.example.com` | At least two labels; not under `amazonaws.com`; no `vpce` label |
| 2 | Access to add records in that domain's **public** DNS | Needed for ACM validation (CNAME) and endpoint-service domain verification (TXT) |
| 3 | A **public** ACM certificate for the name, in ap-southeast-1 | Kiro rejects self-signed and private-CA certificates on private paths too |
| 4 | Confirmation that PrivateLink **cross-Region** access is available with the provider in ap-southeast-1 and the consumer in us-east-1 | Kiro allows an endpoint service in any Region of the partition "if the endpoint service supports it". If it isn't available, run the endpoint service (NLB + collector) in us-east-1 and keep OpenSearch in ap-southeast-1. |
| 5 | Alternatively, an existing endpoint service | Any endpoint service with a verified private DNS name and a public certificate works |

### Setup guideline (platform account, ap-southeast-1)

1. **Certificate.** Request a public ACM certificate for `kiro-otel.<customer-domain>` and add the validation CNAME.
2. **NLB.** Create an internal NLB in the collector VPC's private subnets.
   - TLS listener on 443 with the certificate and a TLS 1.2+ security policy.
   - IP target group on TCP 4318 for the collector service, with an HTTP health check on port 13133, path `/`.
   - If the NLB has a security group, allow inbound 443 for PrivateLink traffic, or turn off *Enforce inbound rules on PrivateLink traffic*.
3. **Endpoint service.** Create a VPC endpoint service on the NLB.
   - Acceptance required: off, or on and accept Kiro's request when it arrives.
   - Allowed principals: `arn:aws:iam::615299732016:root` (Kiro's account for us-east-1 profiles).
   - Private DNS name: `kiro-otel.<customer-domain>`. Add the TXT record AWS shows and start verification. The status must be **Verified**.
   - Supported Regions: add `us-east-1` (cross-Region access).
4. **Secrets.** Set `OTEL_EXPORTER_OTLP_ENDPOINT` to `https://kiro-otel.<customer-domain>` in both Kiro secrets, keeping the bearer tokens.
5. **Kiro console.** On both OpenTelemetry tabs, set Private connectivity to **AWS PrivateLink**, the endpoint service name (`com.amazonaws.vpce.ap-southeast-1.vpce-svc-…`) and Region `ap-southeast-1`. Save, publish, wait about 10 minutes, then Test connection.
6. **Remove the public path.** Delete the CloudFront distribution, VPC origin, edge function and key value store once both exports test green.

### CSV backfill under PrivateLink

The PoC bridge in the Kiro account posts to the public CloudFront URL. With PrivateLink, move it to the platform account and make it pull-based:

- Run the bridge Lambda in the collector VPC, on a schedule (for example 02:30 UTC daily, plus manual backfill).
- It reads the Kiro CSV bucket cross-account. The bucket policy grants the bridge role `s3:ListBucket` and `s3:GetObject` on `kiro/*`.
- It posts directly to the NLB's internal DNS name (or the collector service). No public endpoint is involved.
- It reads the metrics token from the platform account's token secret.

This needs no cross-account event wiring; the bucket policy is the only cross-account grant.

### Operating notes from Kiro's documentation

- There is no public fallback. If the private connection isn't ready, delivery fails.
- Publish well before the 00:30 UTC daily export. A daily export that runs before the connection is ready fails, and Kiro doesn't resend it.
- To change the private DNS name: turn off the export, publish, wait about 5 minutes, then turn it on with the new name.
- To revoke Kiro's access, remove the allowed principal from the endpoint service.

## 11.3 VPC Block Public Access

VPC Block Public Access (BPA) is an account- and Region-level control that blocks traffic through internet gateways, overriding route tables and security groups. The PoC account has it set to **`block-ingress`** in ap-southeast-1 (managed by the account, exclusions allowed).

### What BPA blocks in this design

| Traffic | Path | Under `block-ingress` |
|---|---|---|
| CloudFront → internal ALB | CloudFront VPC origin (service-managed network interfaces in the ALB subnets, inbound through the internet gateway) | Blocked. CloudFormation fails at `Edge/Origin1/VpcOrigin`. |
| Collector → ghcr.io, Secrets Manager, OpenSearch Ingestion | Task public IP → internet gateway | Blocked. Only NAT gateways and egress-only internet gateways may carry traffic. |
| Kiro → CloudFront | Internet → CloudFront edge | Not affected (outside your VPC) |
| OpenSearch domain, OpenSearch Ingestion, S3, CSV bridge Lambda | Not in this VPC | Not affected |

### PoC setting

`"vpcBpaExclusion": true` makes the platform stack create:

```
AWS::EC2::VPCBlockPublicAccessExclusion   VpcId = <PoC VPC>   InternetGatewayExclusionMode = allow-bidirectional
```

- **Scope:** only the PoC VPC. All other VPCs in the Region stay under `block-ingress`.
- **Mode:** `allow-bidirectional` is the only mode that helps here. `allow-egress` applies only when the account mode is `block-bidirectional`, and CloudFront needs inbound access anyway.
- **Ordering:** the collector service and the CloudFront distribution depend on the exclusion, so it exists before the VPC origin and the tasks are created, and it is removed after them.
- **Lifetime:** deleted with the stack. The account-level BPA setting is never changed by this project.

What stays protected inside the excluded VPC:

| Resource | Inbound from the internet |
|---|---|
| Internal ALB | None. No public IP. Security group allows only the CloudFront origin-facing prefix list on port 80. |
| Collector tasks (public IP, outbound only) | None. Security group allows ports 4318 and 13133 from the ALB security group only. |

`scripts/deploy.sh` checks the BPA mode before deploying and stops if BPA is on while the exclusion is off. For other cases (exclusions not allowed, managed by an Organizations declarative policy), see [08-troubleshooting.md](08-troubleshooting.md#vpc-block-public-access).

### Production: no exclusion needed

With the PrivateLink design ([11.2](#112-private-connectivity-aws-privatelink-default-production-option)), the VPC can run under BPA without an exclusion:

- **Inbound:** Kiro reaches the NLB through the VPC endpoint service. PrivateLink doesn't use the internet gateway, so BPA doesn't block it. CloudFront and its VPC origin are removed.
- **Outbound:** move the collector tasks to private subnets without public IPs. Use either a **NAT gateway** (allowed under `block-ingress`; under `block-bidirectional` it needs an `allow-egress` exclusion for the NAT subnet) or **VPC interface endpoints** (Secrets Manager, CloudWatch Logs, ECR API and DKR, STS, OpenSearch Ingestion) plus an S3 gateway endpoint, with the collector image copied to Amazon ECR. The interface-endpoint option needs no internet path at all.
