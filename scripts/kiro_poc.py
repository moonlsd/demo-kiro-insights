#!/usr/bin/env python3
"""Kiro Insights PoC helper. Uses only the Python standard library and the AWS CLI v2.

Subcommands (run from anywhere; AWS credentials come from the usual AWS CLI chain, e.g. AWS_PROFILE):
  outputs              Show the CloudFormation outputs of both stacks
  validate-pipeline    Validate the OpenSearch Ingestion pipeline YAML with the OSIS API
  bootstrap            Configure OpenSearch: security roles, users, index templates, ISM,
                       alert channel and monitors, Dashboards saved objects and settings
  sync-kiro-secrets    Write the collector endpoint and bearer tokens into the Kiro secrets (Kiro Region)
  kiro-console         Print the values to enter in the Kiro console
  simulate daily|events|csv [simulator args]
                       Send synthetic Kiro data through the deployed endpoint. "csv" uploads Kiro-format
                       CSV reports to the CSV bucket, which triggers the backfill bridge.
  csv-backfill [--date YYYY-MM-DD]
                       Re-process Kiro CSV reports already in the bucket (all, or one day)
  verify               End-to-end health check (endpoint, pipeline, collector, documents, DLQ)
  delete-sim-data      Delete all simulator documents (profile_id = sim-profile)

Accounts: by default both stacks are in the account of the current credentials. For two accounts set
KIRO_AWS_PROFILE (Kiro profile account) and PLATFORM_AWS_PROFILE (platform account).
"""
from __future__ import annotations

import base64
import datetime as dt
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CDK_JSON = os.path.join(ROOT, "infra", "cdk.json")
KIRO_STACK = "KiroInsights-KiroSide"
PLATFORM_STACK = "KiroInsights-Platform"
CHANNEL_ID = "kiro-insights-sns"


def ctx():
    with open(CDK_JSON) as f:
        c = json.load(f)["context"]["kiroInsights"]
    c["kiroRegion"] = os.environ.get("KIRO_REGION", c["kiroRegion"])
    c["platformRegion"] = os.environ.get("PLATFORM_REGION", c["platformRegion"])
    return c


def log(msg):
    print(f"[kiro-poc] {msg}", flush=True)


# ---------------------------------------------------------------- AWS CLI helpers

PROFILES = {"kiro": os.environ.get("KIRO_AWS_PROFILE"), "platform": os.environ.get("PLATFORM_AWS_PROFILE")}


def aws(args, region, parse=True, check=True, side="platform"):
    cmd = ["aws", *args, "--region", region, "--output", "json"]
    if PROFILES.get(side):
        cmd += ["--profile", PROFILES[side]]
    p = subprocess.run(cmd, capture_output=True, text=True)
    if check and p.returncode != 0:
        raise SystemExit(f"aws {' '.join(args[:2])} failed: {p.stderr.strip()}")
    if not parse:
        return p
    return json.loads(p.stdout) if p.stdout.strip() else {}


def stack_outputs(stack, region):
    side = "kiro" if stack == KIRO_STACK else "platform"
    d = aws(["cloudformation", "describe-stacks", "--stack-name", stack], region, side=side)
    return {o["OutputKey"]: o["OutputValue"] for o in d["Stacks"][0].get("Outputs", [])}


def secret(arn, region, side="platform"):
    return aws(["secretsmanager", "get-secret-value", "--secret-id", arn, "--query", "SecretString"], region, side=side)


def put_secret(arn, region, value: str, side="kiro"):
    fd, path = tempfile.mkstemp(prefix="kiro-secret-", suffix=".json")
    try:
        os.chmod(path, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(value)
        aws(["secretsmanager", "put-secret-value", "--secret-id", arn, "--secret-string", f"file://{path}"], region, side=side)
    finally:
        os.remove(path)


# ---------------------------------------------------------------- OpenSearch client (basic auth, FGAC internal user)

class OpenSearch:
    def __init__(self, endpoint, username, password):
        self.base = f"https://{endpoint}"
        self.auth = "Basic " + base64.b64encode(f"{username}:{password}".encode()).decode()

    def req(self, method, path, body=None, dashboards=False, headers=None, raw=None, allow=(200, 201)):
        url = self.base + ("/_dashboards" if dashboards else "") + path
        h = {"Authorization": self.auth}
        data = None
        if raw is not None:
            data = raw
        elif body is not None:
            data = json.dumps(body).encode()
            h["Content-Type"] = "application/json"
        if dashboards:
            h["osd-xsrf"] = "true"
            h["securitytenant"] = "global"
        h.update(headers or {})
        r = urllib.request.Request(url, data=data, method=method, headers=h)
        try:
            with urllib.request.urlopen(r, timeout=60) as resp:
                txt = resp.read().decode()
                return resp.status, (json.loads(txt) if txt.strip().startswith(("{", "[")) else txt)
        except urllib.error.HTTPError as e:
            txt = e.read().decode()
            if e.code in allow:
                return e.code, (json.loads(txt) if txt.strip().startswith(("{", "[")) else txt)
            raise SystemExit(f"{method} {path} -> HTTP {e.code}: {txt[:500]}")


def opensearch_from_outputs(po, region, user="admin"):
    arn = po["AdminSecretArn"] if user == "admin" else po["ViewerSecretArn"]
    s = json.loads(secret(arn, region))
    return OpenSearch(po["DomainEndpoint"], s["username"], s["password"])


# ---------------------------------------------------------------- subcommands

def cmd_outputs(_):
    c = ctx()
    for stack, region in ((KIRO_STACK, c["kiroRegion"]), (PLATFORM_STACK, c["platformRegion"])):
        print(f"\n{stack} ({region})")
        for k, v in sorted(stack_outputs(stack, region).items()):
            print(f"  {k:24} {v}")


def render_pipeline(values):
    with open(os.path.join(ROOT, "pipeline", "kiro-insights-pipeline.yaml")) as f:
        body = "\n".join(l for l in f.read().split("\n") if not l.lstrip().startswith("#"))
    for k, v in values.items():
        body = body.replace("{{" + k + "}}", v)
    return body


def cmd_validate_pipeline(_):
    c = ctx()
    region = c["platformRegion"]
    try:
        po = stack_outputs(PLATFORM_STACK, region)
        values = {"REGION": region, "DOMAIN_ENDPOINT": f"https://{po['DomainEndpoint']}",
                  "PIPELINE_ROLE_ARN": po["PipelineRoleArn"], "ARCHIVE_BUCKET": po["ArchiveBucket"]}
    except SystemExit:
        acct = aws(["sts", "get-caller-identity"], region)["Account"]
        # Before the first deploy there is no domain yet. Use a placeholder in the exact format OpenSearch
        # Ingestion checks: search-<domain name>-<26 lowercase letters/digits>.<region>.es.amazonaws.com
        values = {"REGION": region, "DOMAIN_ENDPOINT": f"https://search-kiro-insights-{'a' * 26}.{region}.es.amazonaws.com",
                  "PIPELINE_ROLE_ARN": f"arn:aws:iam::{acct}:role/kiro-insights-osis-pipeline-{region}",
                  "ARCHIVE_BUCKET": "kiro-insights-archive-example"}
    fd, path = tempfile.mkstemp(suffix=".yaml")
    with os.fdopen(fd, "w") as f:
        f.write(render_pipeline(values))
    try:
        r = aws(["osis", "validate-pipeline", "--pipeline-configuration-body", f"file://{path}"], region)
    finally:
        os.remove(path)
    print(json.dumps(r, indent=2))
    sys.exit(0 if r.get("isValid") else 1)


def cmd_bootstrap(_):
    c = ctx()
    region = c["platformRegion"]
    po = stack_outputs(PLATFORM_STACK, region)
    osc = opensearch_from_outputs(po, region)

    log("waiting for the OpenSearch domain")
    for _ in range(60):
        st, h = osc.req("GET", "/_cluster/health", allow=(200, 401, 403, 503))
        if st == 200 and h.get("status") in ("green", "yellow"):
            break
        time.sleep(10)
    else:
        raise SystemExit("domain not healthy after 10 minutes")
    replicas = 0 if h.get("number_of_data_nodes", 1) <= 1 else 1
    log(f"cluster {h['status']}, data nodes={h['number_of_data_nodes']}, replicas={replicas}")

    # --- security: pipeline write role and a read-only viewer
    osc.req("PUT", "/_plugins/_security/api/roles/kiro_ingest", {
        "description": "Kiro Insights: OpenSearch Ingestion pipeline writes to kiro-* indices",
        "cluster_permissions": ["cluster_all"],
        "index_permissions": [{"index_patterns": ["kiro-*"], "allowed_actions": ["indices_all"]}],
    })
    osc.req("PUT", "/_plugins/_security/api/rolesmapping/kiro_ingest", {"backend_roles": [po["PipelineRoleArn"]]})
    log("mapped pipeline role to kiro_ingest")

    osc.req("PUT", "/_plugins/_security/api/roles/kiro_viewer", {
        "description": "Kiro Insights: read-only access to kiro-* indices and Global tenant dashboards",
        "cluster_permissions": ["cluster_composite_ops_ro"],
        "index_permissions": [{"index_patterns": ["kiro-*"], "allowed_actions": ["read"]}],
        "tenant_permissions": [{"tenant_patterns": ["global_tenant"], "allowed_actions": ["kibana_all_read"]}],
    })
    dash_role = "opensearch_dashboards_user"
    st, _ = osc.req("GET", f"/_plugins/_security/api/roles/{dash_role}", allow=(200, 404))
    if st == 404:
        dash_role = "kibana_user"
    viewer = json.loads(secret(po["ViewerSecretArn"], region))
    osc.req("PUT", f"/_plugins/_security/api/internalusers/{viewer['username']}", {
        "password": viewer["password"], "opendistro_security_roles": ["kiro_viewer", dash_role],
    })
    log(f"created read-only user {viewer['username']}")

    # --- index templates and lifecycle
    for name in ("kiro-daily", "kiro-events"):
        with open(os.path.join(ROOT, "opensearch", "index-templates", f"{name}.json")) as f:
            tpl = json.load(f)
        tpl["template"]["settings"]["number_of_replicas"] = replicas
        osc.req("PUT", f"/_index_template/{name}", tpl)
    log("index templates applied")
    for name in ("kiro-daily-retention", "kiro-events-retention"):
        with open(os.path.join(ROOT, "opensearch", "ism", f"{name}.json")) as f:
            pol = json.load(f)
        st, cur = osc.req("GET", f"/_plugins/_ism/policies/{name}", allow=(200, 404))
        q = f"?if_seq_no={cur['_seq_no']}&if_primary_term={cur['_primary_term']}" if st == 200 else ""
        osc.req("PUT", f"/_plugins/_ism/policies/{name}{q}", pol)
    log("ISM policies applied")

    # Create the current indices so index patterns can resolve their fields before data arrives.
    now = dt.datetime.now(dt.timezone.utc)
    for idx in (f"kiro-daily-{now:%Y}", f"kiro-events-chat-{now:%Y.%m}", f"kiro-events-tool-{now:%Y.%m}"):
        st, _ = osc.req("HEAD", f"/{idx}", allow=(200, 404))
        if st == 404:
            osc.req("PUT", f"/{idx}", allow=(200, 400))
    log("current indices exist")

    # --- alerting: SNS channel + monitors
    channel = {"config_id": CHANNEL_ID, "config": {
        "name": "Kiro Insights SNS", "description": "Kiro Insights PoC alerts", "config_type": "sns", "is_enabled": True,
        "sns": {"topic_arn": po["AlertsTopicArn"], "role_arn": po["AlertsRoleArn"]}}}
    st, _ = osc.req("GET", f"/_plugins/_notifications/configs/{CHANNEL_ID}", allow=(200, 404))
    if st == 404:
        osc.req("POST", "/_plugins/_notifications/configs", channel)
    else:
        osc.req("PUT", f"/_plugins/_notifications/configs/{CHANNEL_ID}", {"config": channel["config"]})
    mdir = os.path.join(ROOT, "opensearch", "monitors")
    for fn in sorted(os.listdir(mdir)):
        if not fn.endswith(".json"):
            continue
        with open(os.path.join(mdir, fn)) as f:
            mon = json.loads(f.read().replace("{{CHANNEL_ID}}", CHANNEL_ID))
        st, found = osc.req("POST", "/_plugins/_alerting/monitors/_search",
                            {"query": {"match_phrase": {"monitor.name": mon["name"]}}}, allow=(200, 404))
        hits = found.get("hits", {}).get("hits", []) if st == 200 else []
        if hits:
            osc.req("PUT", f"/_plugins/_alerting/monitors/{hits[0]['_id']}", mon)
        else:
            osc.req("POST", "/_plugins/_alerting/monitors", mon)
    log("alert channel and monitors applied")

    # --- Dashboards
    ndjson_path = os.path.join(ROOT, "opensearch", "dashboards", "kiro-insights.ndjson")
    subprocess.run([sys.executable, os.path.join(ROOT, "opensearch", "dashboards", "build_saved_objects.py")], check=True)
    with open(ndjson_path, "rb") as f:
        payload = f.read()
    boundary = uuid.uuid4().hex
    body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"kiro-insights.ndjson\"\r\n"
            f"Content-Type: application/ndjson\r\n\r\n").encode() + payload + f"\r\n--{boundary}--\r\n".encode()
    st, res = osc.req("POST", "/api/saved_objects/_import?overwrite=true", dashboards=True, raw=body,
                      headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    if not res.get("success"):
        raise SystemExit(f"saved objects import failed: {json.dumps(res)[:1000]}")
    log(f"imported {res.get('successCount')} saved objects")
    osc.req("POST", "/api/opensearch-dashboards/settings", dashboards=True,
            body={"changes": {"dateFormat:tz": "UTC", "defaultIndex": "kiro-daily"}}, allow=(200, 400, 404))
    log("Dashboards settings: timezone UTC, default index pattern kiro-daily")
    log(f"done. Dashboards: {po['DashboardsUrl']}")


def cmd_sync_kiro_secrets(_):
    c = ctx()
    po = stack_outputs(PLATFORM_STACK, c["platformRegion"])
    ko = stack_outputs(KIRO_STACK, c["kiroRegion"])
    endpoint = po["OtlpEndpoint"].rstrip("/")
    tok_m = secret(po["TokenMetricsSecretArn"], c["platformRegion"])
    tok_e = secret(po["TokenEventsSecretArn"], c["platformRegion"])
    put_secret(ko["MetricsSecretArn"], c["kiroRegion"], json.dumps(
        {"OTEL_EXPORTER_OTLP_ENDPOINT": endpoint, "OTEL_EXPORTER_OTLP_HEADERS": f"Authorization=Bearer {tok_m}"}))
    put_secret(ko["EventsSecretArn"], c["kiroRegion"], json.dumps(
        {"OTEL_EXPORTER_OTLP_ENDPOINT": endpoint, "OTEL_EXPORTER_OTLP_HEADERS": f"Authorization=Bearer {tok_e}"}))
    log(f"Kiro secrets in {c['kiroRegion']} now point to {endpoint}")
    kvs = po.get("EdgeTokenStoreArn")
    if kvs:
        etag = aws(["cloudfront-keyvaluestore", "describe-key-value-store", "--kvs-arn", kvs], "us-east-1")["ETag"]
        for key, tok in (("token-metrics", tok_m), ("token-events", tok_e)):
            digest = hashlib.sha256(tok.encode()).hexdigest()
            etag = aws(["cloudfront-keyvaluestore", "put-key", "--kvs-arn", kvs, "--key", key, "--value", digest,
                        "--if-match", etag], "us-east-1")["ETag"]
        log("CloudFront edge token store updated (SHA-256 digests only)")


def cmd_kiro_console(_):
    c = ctx()
    ko = stack_outputs(KIRO_STACK, c["kiroRegion"])
    po = stack_outputs(PLATFORM_STACK, c["platformRegion"])
    print(f"""
Kiro console ({c['kiroRegion']}) > Controls > <your policy> > Edit > Rules and settings
  > Privacy and telemetry > Kiro user activity reports

OpenTelemetry metrics tab
  Connection: Turn on
  OpenTelemetry credentials : {ko['MetricsSecretArn']}
  OpenTelemetry protocol    : HTTP/protobuf
  OpenTelemetry temporality : Delta
  Private connectivity      : Public internet
  Save to draft > Test connection > Publish

OpenTelemetry real-time events tab
  Connection: Turn on
  Event export credentials  : {ko['EventsSecretArn']}
  Private connectivity      : Public internet
  Save to draft > Test connection > Publish

CSV report tab (backfill source)
  CSV report settings       : Turn on
  CSV destination           : {ko.get('CsvDestinationUri', '(csvBackfill disabled)')}
  Save to draft > Publish

Collector endpoint (inside both secrets): {po['OtlpEndpoint']}
Dashboards: {po['DashboardsUrl']}
""")


def cmd_simulate(argv):
    if not argv or argv[0] not in ("daily", "events", "csv"):
        raise SystemExit("usage: kiro_poc.py simulate daily|events|csv [--days N --users N --skip-day D | --minutes M --rate R | --only-day D]")
    c = ctx()
    if argv[0] == "csv":
        ko = stack_outputs(KIRO_STACK, c["kiroRegion"])
        if "CsvBucketName" not in ko:
            raise SystemExit("csvBackfill is disabled in infra/cdk.json")
        with tempfile.TemporaryDirectory() as d:
            subprocess.run([sys.executable, os.path.join(ROOT, "simulator", "kiro_sim.py"), "csv", "--out", d, *argv[1:]], check=True)
            aws(["s3", "cp", os.path.join(d, "kiro"), f"s3://{ko['CsvBucketName']}/kiro", "--recursive"], c["kiroRegion"],
                parse=False, side="kiro")
        log(f"uploaded CSV reports to s3://{ko['CsvBucketName']}/kiro/ (the bridge processes them within seconds)")
        return
    po = stack_outputs(PLATFORM_STACK, c["platformRegion"])
    tok = secret(po["TokenMetricsSecretArn" if argv[0] == "daily" else "TokenEventsSecretArn"], c["platformRegion"])
    cmd = [sys.executable, os.path.join(ROOT, "simulator", "kiro_sim.py"), argv[0],
           "--endpoint", po["OtlpEndpoint"], "--token", tok, *argv[1:]]
    sys.exit(subprocess.call(cmd))


def cmd_csv_backfill(argv):
    c = ctx()
    ko = stack_outputs(KIRO_STACK, c["kiroRegion"])
    if "CsvBridgeFunctionName" not in ko:
        raise SystemExit("csvBackfill is disabled in infra/cdk.json")
    date = argv[argv.index("--date") + 1] if "--date" in argv else None
    payload = json.dumps({"backfill": {"date": date} if date else {}})
    fd, out = tempfile.mkstemp(suffix=".json")
    os.close(fd)
    try:
        aws(["lambda", "invoke", "--function-name", ko["CsvBridgeFunctionName"], "--cli-binary-format", "raw-in-base64-out",
             "--payload", payload, out], c["kiroRegion"], side="kiro")
        with open(out) as f:
            log(f"backfill result: {f.read()}")
    finally:
        os.remove(out)


def cmd_verify(_):
    c = ctx()
    region = c["platformRegion"]
    po = stack_outputs(PLATFORM_STACK, region)
    ok = True

    def check(name, cond, detail=""):
        nonlocal ok
        ok &= bool(cond)
        print(f"  [{'OK' if cond else 'FAIL'}] {name} {detail}")

    print("Endpoint")
    def status(url, method="POST", headers=None):
        try:
            r = urllib.request.Request(url, data=b"{}" if method == "POST" else None, method=method, headers=headers or {})
            with urllib.request.urlopen(r, timeout=20) as resp:
                return resp.status
        except urllib.error.HTTPError as e:
            return e.code
        except Exception as e:  # noqa: BLE001
            return str(e)
    s = status(po["OtlpEndpoint"] + "/v1/metrics", headers={"Content-Type": "application/json"})
    check("POST /v1/metrics without token is rejected", s == 401, f"(HTTP {s})")
    tok = secret(po["TokenMetricsSecretArn"], region)
    s = status(po["OtlpEndpoint"] + "/v1/metrics", headers={"Content-Type": "application/json", "Authorization": f"Bearer {tok}"})
    check("POST /v1/metrics with token is accepted", s == 200, f"(HTTP {s})")

    s = status(po["OtlpEndpoint"] + "/", method="GET")
    check("GET / is rejected", s in (403, 404), f"(HTTP {s})")

    print("Pipeline and collector")
    p = aws(["osis", "get-pipeline", "--pipeline-name", po["PipelineName"]], region)["Pipeline"]
    check("OpenSearch Ingestion pipeline is ACTIVE", p["Status"] == "ACTIVE", f"({p['Status']})")
    svc = aws(["ecs", "describe-services", "--cluster", po["ClusterName"], "--services", po["ServiceName"]], region)["services"][0]
    check("collector tasks running", svc["runningCount"] >= 1, f"({svc['runningCount']}/{svc['desiredCount']})")
    dlq = aws(["s3api", "list-objects-v2", "--bucket", po["ArchiveBucket"], "--prefix", "dlq/", "--max-items", "5"], region)
    n_dlq = len(dlq.get("Contents", []))
    check("no documents in the DLQ", n_dlq == 0, f"({n_dlq} objects under s3://{po['ArchiveBucket']}/dlq/)")

    print("Data")
    osc = opensearch_from_outputs(po, region)
    for pattern in ("kiro-daily-*", "kiro-events-chat-*", "kiro-events-tool-*", "kiro-events-other-*"):
        st, r = osc.req("GET", f"/{pattern}/_count", allow=(200, 404))
        print(f"  {pattern:22} {r.get('count', 0) if st == 200 else 0} documents")
    st, r = osc.req("POST", "/kiro-daily-*/_search", {"size": 0, "aggs": {
        "latest": {"max": {"field": "activity_date", "format": "yyyy-MM-dd"}},
        "days": {"cardinality": {"field": "activity_date"}},
        "real": {"filter": {"bool": {"must_not": {"term": {"profile_id": "sim-profile"}}}}}}}, allow=(200, 404))
    if st == 200:
        a = r["aggregations"]
        print(f"  daily: latest activity_date={a['latest'].get('value_as_string')}, days with data={a['days']['value']}, "
              f"non-simulated documents={a['real']['doc_count']}")
    st, r = osc.req("POST", "/kiro-events-chat-*/_search", {"size": 0, "aggs": {"latest": {"max": {"field": "event_time"}}}}, allow=(200, 404))
    if st == 200:
        print(f"  events: latest chat event_time={r['aggregations']['latest'].get('value_as_string')}")
    ko = stack_outputs(KIRO_STACK, c["kiroRegion"])
    if "CsvBucketName" in ko:
        lst = aws(["s3api", "list-objects-v2", "--bucket", ko["CsvBucketName"], "--prefix", "kiro/AWSLogs/"], c["kiroRegion"], side="kiro")
        keys = sorted(o["Key"] for o in lst.get("Contents", []) if "/user_report/" in o["Key"])
        print(f"  CSV reports in s3://{ko['CsvBucketName']}/kiro/: {len(keys)}" + (f", latest {keys[-1].split('/user_report/')[1]}" if keys else ""))
    print("\nAll checks passed." if ok else "\nSome checks failed. See docs/08-troubleshooting.md.")
    sys.exit(0 if ok else 1)


def cmd_delete_sim_data(_):
    c = ctx()
    po = stack_outputs(PLATFORM_STACK, c["platformRegion"])
    osc = opensearch_from_outputs(po, c["platformRegion"])
    st, r = osc.req("POST", "/kiro-*/_delete_by_query?conflicts=proceed&refresh=true",
                    {"query": {"term": {"profile_id": "sim-profile"}}}, allow=(200, 404))
    log(f"deleted {r.get('deleted', 0) if st == 200 else 0} simulator documents")
    ko = stack_outputs(KIRO_STACK, c["kiroRegion"])
    if "CsvBucketName" in ko:
        # The simulator writes its CSV reports under the fake account 000000000000.
        aws(["s3", "rm", f"s3://{ko['CsvBucketName']}/kiro/AWSLogs/000000000000/", "--recursive"], c["kiroRegion"],
            parse=False, side="kiro")
        log("deleted simulated CSV reports from the CSV bucket")


COMMANDS = {
    "outputs": cmd_outputs, "validate-pipeline": cmd_validate_pipeline, "bootstrap": cmd_bootstrap,
    "sync-kiro-secrets": cmd_sync_kiro_secrets, "kiro-console": cmd_kiro_console, "simulate": cmd_simulate,
    "csv-backfill": cmd_csv_backfill, "verify": cmd_verify, "delete-sim-data": cmd_delete_sim_data,
}

if __name__ == "__main__":
    if len(sys.argv) < 2 or sys.argv[1] not in COMMANDS:
        print(__doc__)
        sys.exit(2)
    COMMANDS[sys.argv[1]](sys.argv[2:])
