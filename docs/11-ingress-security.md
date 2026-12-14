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

```
Kiro (us-east-1, account 615299732016)
  └─ interface VPC endpoint (in Kiro's VPC, created by Kiro) ──PrivateLink, cross-Region──►
       VPC endpoint service (platform account, ap-southeast-1)
         private DNS name: kiro-otel.<customer-domain>   (verified with a TXT record)
         allowed principal: arn:aws:iam::615299732016:root
         supported Regions: us-east-1
           └─ internal NLB :443, TLS listener, ACM public certificate for kiro-otel.<customer-domain>
                └─ target group: collector tasks, TCP 4318, health check HTTP :13133 /
                     └─ collector (unchanged) → OpenSearch Ingestion → OpenSearch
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
