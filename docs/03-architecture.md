# 3. Architecture

## 3.1 PoC architecture (what the code deploys)

```mermaid
flowchart TB
    subgraph kiroacct["Kiro profile account (us-east-1)"]
        KIRO["Kiro service"]
        subgraph kside["KiroInsights-KiroSide stack"]
            SEC["Secrets otel-metrics, otel-events"]
            KMS["KMS key<br/>q.amazonaws.com may decrypt via Secrets Manager"]
            CSVB[("S3 CSV bucket")]
            BRIDGE["Lambda csv-bridge<br/>CSV to the same OTLP datapoints, metrics token"]
        end
    end

    subgraph platform["KiroInsights-Platform stack (default ap-southeast-1)"]
        CF["CloudFront<br/>https://dxxxx.cloudfront.net, public certificate"]
        FN["CloudFront Function<br/>POST /v1/metrics or /v1/logs with a valid token digest<br/>else 401 or 404"]
        ALB["Internal ALB :80<br/>POST /v1/metrics and /v1/logs only, else 404"]
        COL["ECS Fargate: OpenTelemetry Collector<br/>contrib 0.166.0, ARM64<br/>bearer-token check, keep service.name=kiro-enterprise only<br/>normalize attributes, doc_id"]
        subgraph osi["OpenSearch Ingestion pipeline kiro-insights"]
            ENTRY["kiro-entry"]
            DAILY["kiro-daily: flatten"]
            EVENTS["kiro-events: flatten, route chat / tool / other"]
        end
        RAW[("S3 raw/")]
        DLQ[("S3 dlq/")]
        subgraph os["OpenSearch Service domain kiro-insights: 2.19, FGAC, encrypted"]
            IDXD[("kiro-daily-YYYY")]
            IDXE[("kiro-events-chat / -tool- / -other-YYYY.MM")]
            DASH["5 dashboards<br/>users: admin (full), kiro-viewer (read-only)"]
            MON["4 alert monitors"]
        end
        SNS["SNS topic, optional e-mail"]
    end

    KIRO -. "reads endpoint and token" .-> SEC
    SEC -.- KMS
    KIRO -- "OTel daily metrics, HTTP/protobuf" --> CF
    KIRO -- "OTel real-time events, gzip" --> CF
    KIRO -- "CSV report 02:00 UTC" --> CSVB
    CSVB -- "ObjectCreated" --> BRIDGE
    BRIDGE -- "OTLP" --> CF
    CF --- FN
    CF -- "VPC origin, private" --> ALB
    ALB --> COL
    COL -- "SigV4, osis:Ingest" --> ENTRY
    ENTRY -- "raw copy" --> RAW
    ENTRY -- "metrics" --> DAILY
    ENTRY -- "logs" --> EVENTS
    DAILY -- "_id = doc_id" --> IDXD
    EVENTS -- "_id = doc_id" --> IDXE
    DAILY -. "failures" .-> DLQ
    EVENTS -. "failures" .-> DLQ
    IDXD --> DASH
    IDXE --> DASH
    IDXD --> MON
    IDXE --> MON
    MON --> SNS
```

All calls into CloudFront are HTTPS with `Authorization: Bearer <token>`.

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
