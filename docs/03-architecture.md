# 3. Architecture

## 3.1 PoC architecture (what the code deploys)

```
 Kiro profile (us-east-1)                         Platform Region (default ap-southeast-1)
 ─────────────────────────                        ─────────────────────────────────────────────────────────────
 Kiro service                                     
  ├─ OTel daily metrics (HTTP/protobuf) ─┐        
  ├─ OTel real-time events (gzip)  ──────┤        
  └─ CSV report 02:00 UTC ─► S3 ─► Lambda csv-bridge (CSV → same OTLP datapoints, metrics token)
                                         │ HTTPS, Authorization: Bearer <token>
 KiroInsights-KiroSide stack             ▼
  • KMS key (q.amazonaws.com decrypt     CloudFront  (https://dxxxx.cloudfront.net, public certificate)
    via Secrets Manager)                     │ CloudFront Function: POST /v1/metrics|/v1/logs + valid token digest, else 401/404
  • secrets otel-metrics, otel-events        │ VPC origin (private, no public ALB)
  • CSV bucket + csv-bridge Lambda           ▼
                                         Internal ALB  :80  POST /v1/metrics, /v1/logs only; everything else 404
                                             │
                                             ▼
                                         ECS Fargate: OpenTelemetry Collector (contrib 0.166.0, ARM64)
                                           bearer-token check · keep service.name=kiro-enterprise only
                                           normalize attributes · doc_id
                                             │ SigV4 (osis:Ingest)
                                             ▼
                                         OpenSearch Ingestion pipeline "kiro-insights"
                                           kiro-entry → raw copy to S3 (raw/)
                                             ├─ kiro-daily  : flatten → kiro-daily-YYYY        (_id = doc_id)
                                             └─ kiro-events : flatten → kiro-events-chat-YYYY.MM / -tool- / -other-
                                             │                              failures → S3 dlq/
                                             ▼
                                         OpenSearch Service domain "kiro-insights" (2.19, FGAC, encrypted)
                                           5 dashboards · 4 alert monitors → SNS (optional e-mail)
                                           users: admin (full), kiro-viewer (read-only)
```

| Component | Why |
|---|---|
| CloudFront + VPC origin | Gives Kiro a public HTTPS name with a publicly trusted certificate without owning a domain. The ALB stays private; its security group accepts only CloudFront's origin-facing prefix list. |
| CloudFront Function + key value store | Rejects requests without a valid Kiro token at the edge. See [11-ingress-security.md](11-ingress-security.md) for every layer that limits traffic to Kiro. |
| CSV bucket + bridge Lambda (Kiro account) | Kiro's CSV report replayed as OTLP through the same pipeline, to fill days the OTel export missed ([12-csv-backfill.md](12-csv-backfill.md)). |
| VPC BPA exclusion (`vpcBpaExclusion`) | The PoC account has VPC Block Public Access set to `block-ingress` in ap-southeast-1. That blocks both CloudFront VPC origins and the collector's outbound traffic through the internet gateway. An `allow-bidirectional` exclusion for this VPC only lets both work; the account setting is unchanged. Security groups remain the inbound control ([11-ingress-security.md](11-ingress-security.md#113-vpc-block-public-access)). |
| Internal ALB | Health checks, rolling updates, and a path/method allowlist in front of the collector. |
| Collector (ECS Fargate) | Token check, filtering, all data shaping, SigV4 signing. Runs in public subnets with a public IP for outbound traffic only (no NAT gateway); inbound is allowed only from the ALB. |
| OpenSearch Ingestion | Managed OTLP intake, raw S3 archive, DLQ, routing to indices. |
| OpenSearch Service | Storage, dashboards, alerting, retention (ISM), access control. |

### Design decisions

1. **Daily path is synchronous.** The collector's metrics pipeline has no batch processor and no sending queue. If OpenSearch Ingestion rejects data, Kiro gets the error and uses its own retries. A queue would let the collector accept data that is lost later, and Kiro would count the day as delivered.
2. **Kiro's Delta temporality is kept.** Each daily datapoint is one full day's total. No conversion is needed for document storage.
3. **Documents are dated by activity day.** `activity_date` comes from Kiro's `date` attribute; dashboards use it as the time field.
4. **Idempotent document IDs.** Daily: SHA-256 of date, user, client, metric, breakdown. Chat events: `message_id`. Tool events: `tool_use_id`. Resent data overwrites.
5. **All shaping happens in the collector**, where it is easy to test locally (`local/run-local-test.sh`). The ingestion pipeline only moves attributes to the top level and routes.
6. **Raw archive in S3.** Every record that reaches OpenSearch Ingestion is also stored unchanged, for replay.

## 3.2 Is the design valid with the Kiro profile in us-east-1 and OpenSearch in ap-southeast-1?

**Yes, with the public-internet ingress used in this PoC.** The details:

| Concern | Finding |
|---|---|
| Where Kiro's KMS key and secrets must be | In the **Kiro profile's account and Region (us-east-1)**. Kiro rejects a secret in another Region. The `KiroInsights-KiroSide` stack deploys them there. |
| Where the collector endpoint can be | Anywhere reachable over HTTPS with a public certificate. Kiro reads only the URL from the secret. CloudFront receives Kiro's traffic at an edge near us-east-1 and carries it to the VPC origin in ap-southeast-1. |
| Real-time events availability | Depends on the **profile** Region (us-east-1 qualifies), not on the destination Region. |
| Private connectivity (production) | Default option: **AWS PrivateLink** to an endpoint service in ap-southeast-1 with cross-Region access for us-east-1, provided by the customer ([11-ingress-security.md](11-ingress-security.md#112-private-connectivity-aws-privatelink-default-production-option)). Not deployed by the PoC. |
| OpenSearch Ingestion → OpenSearch | Same Region (ap-southeast-1). The collector signs for `osis` in ap-southeast-1. |
| Latency | Irrelevant for daily metrics. Events arrive in seconds either way. |
| Data residency | Kiro processes requests in us-east-1; this design stores a copy of the usage data (user IDs, emails, counts, tool names) in Singapore. Confirm that your data-residency policy allows this ([10-open-questions.md](10-open-questions.md)). |
| Time zones | All Kiro days are UTC. Dashboards are set to UTC so a day isn't split for viewers in UTC+7/UTC+8. |
| Cost | No cross-Region data transfer charge on your side for Kiro → CloudFront. CloudFront → AWS origin transfer is not charged. |

Any Region with **CloudFront VPC origins** and **OpenSearch Ingestion** works as the platform Region; ap-southeast-1 has both.

## 3.3 Production target (not deployed by the PoC)

See [09-production-hardening.md](09-production-hardening.md), [11-ingress-security.md](11-ingress-security.md) and [13-multi-account.md](13-multi-account.md): private ingress through PrivateLink, separate Kiro and observability accounts, VPC-only domain with SAML through IAM Identity Center, multi-AZ domain with dedicated manager nodes, persistent buffering, two or more collector tasks, WAF, and least-privilege roles.
