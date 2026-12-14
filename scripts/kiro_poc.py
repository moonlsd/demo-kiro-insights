#!/usr/bin/env python3
"""Kiro Insights PoC helper. Uses only the Python standard library and the AWS CLI v2.
Full reference: docs/15-helper-commands.md

Usage: python3 scripts/kiro_poc.py <command> [options]

Setup (run by scripts/deploy.sh; each can be re-run on its own)
  validate-pipeline    Validate pipeline/kiro-insights-pipeline.yaml with the OpenSearch Ingestion API.
                       Works before the first deploy (uses a placeholder domain endpoint).        [read-only]
  bootstrap            Configure OpenSearch: index templates, ISM, current indices, pipeline role mapping,
                       read-only user, SNS channel, monitors, dashboards, index-pattern fields, UTC.
                       Warns about indices created without the templates.                         [changes]
  sync-kiro-secrets    Write the CloudFront URL and bearer tokens into the Kiro secrets (Kiro Region),
                       and the token digests into the CloudFront key value store.                 [changes]
  kiro-console         Print the values to enter in the Kiro console.                             [read-only]
  outputs              Show the CloudFormation outputs of both stacks.                            [read-only]

Demo data
  simulate daily  [--days N] [--users N] [--skip-day YYYY-MM-DD ...] [--gzip]
                       Daily metrics for the past N days (default 14, 25 users) through CloudFront.
  simulate events [--minutes M] [--rate R] [--users N]
                       Real-time chat and tool-call events for M minutes (default 5, 1 request/s).
  simulate csv    [--days N | --only-day YYYY-MM-DD ...] [--users N]
                       Kiro-format CSV reports uploaded to the CSV bucket; the bridge replays them.
  delete-sim-data      Delete simulator documents (profile_id = sim-profile) and simulated CSV files. [changes]
  csv-backfill [--date YYYY-MM-DD]
                       Re-process Kiro CSV reports already in the bucket (all, or one day).     [changes]

Checks and repair
  verify               End-to-end health check: endpoint (401/200/404), pipeline, collector tasks,
                       DLQ, document counts, index mappings, CSV reports. Exit code 1 on failure. [read-only]
  diagnose [--hours N] Follow the data from the pipeline to OpenSearch: raw archive, DLQ (with the
                       first failure), indices, role mapping and permissions, pipeline metrics, latest
                       pipeline and collector log errors (default: last 3 hours).                 [read-only]
  refresh-index-patterns
                       Reload the field lists of the Kiro index patterns (fixes "Could not locate that
                       index-pattern-field"). Also part of bootstrap.                             [changes]
  recreate-indices <index> [<index> ...]
                       Delete the named kiro-* indices (exact names) and recreate them from the templates.
                       Asks for confirmation; their documents are lost.                           [destructive]
  restart-pipeline     Stop and start the OpenSearch Ingestion pipeline (5-15 min). Records buffered in
                       the pipeline are dropped; they stay in the raw S3 archive.                 [disruptive]

Environment
  AWS_PROFILE                          Credentials for a single-account deployment.
  KIRO_AWS_PROFILE, PLATFORM_AWS_PROFILE
                                       Credentials per account for a two-account deployment.
  KIRO_REGION, PLATFORM_REGION         Override the Regions from infra/cdk.json for this script only.
"""
from __future__ import annotations

import base64
import datetime as dt
import hashlib
import json
import os
import re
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

    # Templates, lifecycle and current indices come BEFORE the pipeline role is mapped. The pipeline's
    # OpenSearch sinks create the current monthly index as soon as they have permission; if the template
    # didn't exist yet, that index would get dynamic mappings (text fields, not aggregatable).
    # --- index templates and lifecycle
    for name in ("kiro-daily", "kiro-events"):
        with open(os.path.join(ROOT, "opensearch", "index-templates", f"{name}.json")) as f:
            tpl = json.load(f)
        tpl["template"]["settings"]["number_of_replicas"] = replicas
        osc.req("PUT", f"/_index_template/{name}", tpl)
    log("index templates applied")
    # Indices the pipeline created before the templates existed keep the default of 1 replica, which can't
    # be allocated on a single-node domain (yellow). Align them with the templates.
    osc.req("PUT", "/kiro-*/_settings", {"index": {"number_of_replicas": replicas}}, allow=(200, 404))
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
    check_index_mappings(osc)

    # --- security: pipeline write role and a read-only viewer
    osc.req("PUT", "/_plugins/_security/api/roles/kiro_ingest", {
        "description": "Kiro Insights: OpenSearch Ingestion pipeline writes to kiro-* indices",
        # cluster_all covers only "cluster:*" actions. The _bulk API is checked as the cluster-level action
        # "indices:data/write/bulk", so it must be granted explicitly (it is part of cluster_composite_ops).
        "cluster_permissions": ["cluster_all", "cluster_composite_ops", "indices:data/write/bulk*",
                                "indices:admin/template/*", "indices:admin/index_template/*"],
        "index_permissions": [{"index_patterns": ["kiro-*"], "allowed_actions": ["indices_all"]}],
    })
    st, cur = osc.req("GET", "/_plugins/_security/api/rolesmapping/kiro_ingest", allow=(200, 404))
    newly_mapped = st != 200 or po["PipelineRoleArn"] not in cur.get("kiro_ingest", {}).get("backend_roles", [])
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
    refresh_index_patterns(osc)
    osc.req("POST", "/api/opensearch-dashboards/settings", dashboards=True,
            body={"changes": {"dateFormat:tz": "UTC", "defaultIndex": "kiro-daily"}}, allow=(200, 400, 404))
    log("Dashboards settings: timezone UTC, default index pattern kiro-daily")

    # The pipeline starts before this mapping exists. Its OpenSearch sinks retry until they have permission,
    # and records wait in the pipeline buffer meanwhile, so no restart is needed.
    if newly_mapped:
        log("pipeline role mapped for the first time: the pipeline's sinks pick it up on their next retry")
    log(f"done. Dashboards: {po['DashboardsUrl']}")


INDEX_PATTERNS = {"kiro-daily": "kiro-daily-*", "kiro-events-chat": "kiro-events-chat-*", "kiro-events-tool": "kiro-events-tool-*"}


def refresh_index_patterns(osc):
    """Stores the field list in each index pattern, like 'Refresh field list' in Dashboards Management.
    Imported index patterns have no field list, so visualizations report 'Could not locate that index-pattern-field'."""
    meta = "&".join(f"meta_fields={m}" for m in ("_source", "_id", "_type", "_index", "_score"))
    for pid, pattern in INDEX_PATTERNS.items():
        st, r = osc.req("GET", f"/api/index_patterns/_fields_for_wildcard?pattern={pattern}&{meta}",
                        dashboards=True, allow=(200, 404))
        fields = r.get("fields", []) if st == 200 else []
        if not fields:
            log(f"index pattern {pattern}: no fields found (does a matching index exist?)")
            continue
        st, cur = osc.req("GET", f"/api/saved_objects/index-pattern/{pid}", dashboards=True)
        attrs = cur["attributes"]
        osc.req("PUT", f"/api/saved_objects/index-pattern/{pid}", dashboards=True, body={"attributes": {
            "title": attrs["title"], "timeFieldName": attrs.get("timeFieldName"), "fields": json.dumps(fields)}})
        log(f"index pattern {pattern}: {len(fields)} fields")


def cmd_refresh_index_patterns(_):
    c = ctx()
    po = stack_outputs(PLATFORM_STACK, c["platformRegion"])
    refresh_index_patterns(opensearch_from_outputs(po, c["platformRegion"]))


def check_index_mappings(osc):
    """Warns about kiro-* indices that were created without the index templates (dynamic mappings)."""
    st, r = osc.req("GET", "/kiro-*/_mapping/field/user_id", allow=(200, 404))
    bad = []
    for idx, m in (r.items() if st == 200 else []):
        t = m.get("mappings", {}).get("user_id", {}).get("mapping", {}).get("user_id", {}).get("type")
        if t and t != "keyword":
            bad.append(idx)
    if bad:
        log("WARNING: these indices were created without the Kiro template (user_id is not a keyword field),")
        log("         so dashboards can't aggregate on them: " + ", ".join(sorted(bad)))
        log("         Fix: python3 scripts/kiro_poc.py recreate-indices " + " ".join(sorted(bad)))


def cmd_recreate_indices(argv):
    """Deletes the named kiro-* indices (their documents are lost) and recreates them from the templates."""
    names = [a for a in argv if a.startswith("kiro-")]
    if not names or any("*" in n for n in names):
        raise SystemExit("usage: kiro_poc.py recreate-indices <index> [<index> ...]   (exact kiro-* names, no wildcards)")
    c = ctx()
    po = stack_outputs(PLATFORM_STACK, c["platformRegion"])
    osc = opensearch_from_outputs(po, c["platformRegion"])
    for n in names:
        st, r = osc.req("GET", f"/{n}/_count", allow=(200, 404))
        print(f"  {n}: {r.get('count', 0) if st == 200 else 'not found'} documents")
    if input("Delete these indices and their documents, then recreate them from the templates? [y/N] ").strip().lower() != "y":
        raise SystemExit(1)
    for n in names:
        osc.req("DELETE", f"/{n}", allow=(200, 404))
        osc.req("PUT", f"/{n}", allow=(200, 400))
        log(f"recreated {n}")
    check_index_mappings(osc)
    refresh_index_patterns(osc)
    log("re-send the data for these indices (simulate events / simulate daily) or replay it")


def restart_pipeline(po, region):
    name = po["PipelineName"]

    def wait(target, minutes=20):
        for _ in range(minutes * 6):
            s = aws(["osis", "get-pipeline", "--pipeline-name", name], region)["Pipeline"]["Status"]
            if s == target:
                return
            time.sleep(10)
        raise SystemExit(f"pipeline {name} did not reach {target} in {minutes} minutes")

    log(f"restarting pipeline {name} so its OpenSearch sinks start with the new permissions (5-15 minutes)")
    log("records buffered in the pipeline are dropped; they are kept in the raw S3 archive")
    status = aws(["osis", "get-pipeline", "--pipeline-name", name], region)["Pipeline"]["Status"]
    if status != "STOPPED":
        aws(["osis", "stop-pipeline", "--pipeline-name", name], region)
        wait("STOPPED")
    aws(["osis", "start-pipeline", "--pipeline-name", name], region)
    wait("ACTIVE")
    log("pipeline ACTIVE")


def cmd_restart_pipeline(_):
    c = ctx()
    restart_pipeline(stack_outputs(PLATFORM_STACK, c["platformRegion"]), c["platformRegion"])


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
    check_index_mappings(osc)
    print("  (kiro-events-other-* stays at 0 until Kiro sends a record that is neither a chat nor a tool event,"
          " for example Test connection)")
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


def cmd_diagnose(argv):
    """Follows the data from the collector to OpenSearch and prints where it stops. Read-only."""
    c = ctx()
    region = c["platformRegion"]
    po = stack_outputs(PLATFORM_STACK, region)
    hours = int(argv[argv.index("--hours") + 1]) if "--hours" in argv else 3
    now_ms = int(time.time() * 1000)
    start_ms = now_ms - hours * 3600 * 1000

    def section(t):
        print(f"\n===== {t}")

    def try_aws(args, **kw):
        p = aws(args, region, parse=False, check=False, **kw)
        if p.returncode != 0:
            print(f"  (aws {' '.join(args[:2])} failed: {p.stderr.strip()[:300]})")
            return None
        try:
            return json.loads(p.stdout) if p.stdout.strip() else {}
        except json.JSONDecodeError:
            return {}  # commands such as "s3 cp" print progress text, not JSON

    bucket = po["ArchiveBucket"]
    section(f"1. Raw archive s3://{bucket}/raw/  (proves OpenSearch Ingestion received data)")
    for prefix in ("raw/", "dlq/"):
        r = try_aws(["s3api", "list-objects-v2", "--bucket", bucket, "--prefix", prefix, "--max-items", "200"])
        objs = (r or {}).get("Contents", [])
        print(f"  {prefix:5} {len(objs)} objects" + (f", newest {max(o['LastModified'] for o in objs)}" if objs else ""))
        if prefix == "dlq/" and objs:
            section("2. First DLQ object (failure reason)")
            key = sorted(objs, key=lambda o: o["LastModified"])[-1]["Key"]
            fd, tmp = tempfile.mkstemp()
            os.close(fd)
            try:
                try_aws(["s3", "cp", f"s3://{bucket}/{key}", tmp, "--quiet"])
                with open(tmp, "rb") as f:
                    data = f.read()
                if data[:2] == b"\x1f\x8b":
                    import gzip
                    data = gzip.decompress(data)
                print(f"  {key}\n  {data[:3000].decode('utf-8', 'replace')}")
            finally:
                os.remove(tmp)
        if prefix == "raw/" and objs:
            section("2a. Sample raw record (shape of the event inside the pipeline)")
            key = sorted(objs, key=lambda o: o["LastModified"])[-1]["Key"]
            fd, tmp = tempfile.mkstemp()
            os.close(fd)
            try:
                try_aws(["s3", "cp", f"s3://{bucket}/{key}", tmp, "--quiet"])
                with open(tmp, "rb") as f:
                    data = f.read()
                if data[:2] == b"\x1f\x8b":
                    import gzip
                    data = gzip.decompress(data)
                print("  " + data.split(b"\n", 1)[0][:2500].decode("utf-8", "replace"))
            finally:
                os.remove(tmp)

    section("3. OpenSearch indices (all non-system) and pipeline role mapping")
    osc = opensearch_from_outputs(po, region)
    st, r = osc.req("GET", "/_cat/indices?format=json&h=index,docs.count,health&s=index", allow=(200, 403))
    for row in (r if st == 200 else []):
        if not row["index"].startswith("."):
            print(f"  {row['index']:40} docs={row['docs.count']:>8} {row['health']}")
    st, r = osc.req("GET", "/_plugins/_security/api/rolesmapping/kiro_ingest", allow=(200, 404))
    print(f"  kiro_ingest mapping: {json.dumps(r.get('kiro_ingest', {}).get('backend_roles')) if st == 200 else 'MISSING (run bootstrap)'}")
    print(f"  expected backend role: {po['PipelineRoleArn']}")
    st, r = osc.req("GET", "/_plugins/_security/api/roles/kiro_ingest", allow=(200, 404))
    perms = r.get("kiro_ingest", {}).get("cluster_permissions", []) if st == 200 else []
    print(f"  kiro_ingest cluster permissions: {perms}"
          + ("" if "indices:data/write/bulk*" in perms else "   <- missing bulk permission, run bootstrap"))

    section("4. OpenSearch Ingestion metrics (sums over the last %dh)" % hours)
    lm = try_aws(["cloudwatch", "list-metrics", "--namespace", "AWS/OSIS",
                  "--dimensions", f"Name=PipelineName,Value={po['PipelineName']}"]) or {}
    wanted = ("recordsIn", "recordsOut", "documentsSuccess", "documentErrors", "bulkRequestErrors",
              "bulkBadRequestErrors", "dlqS3RecordsSuccess", "recordsProcessed", "requestsReceived",
              "successRequests", "badRequests", "recordsFailed")
    names = sorted({m["MetricName"] for m in lm.get("Metrics", []) if any(w in m["MetricName"] for w in wanted)})
    iso = lambda ms: dt.datetime.fromtimestamp(ms / 1000, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    for n in names[:60]:
        s = try_aws(["cloudwatch", "get-metric-statistics", "--namespace", "AWS/OSIS", "--metric-name", n,
                     "--dimensions", f"Name=PipelineName,Value={po['PipelineName']}",
                     "--start-time", iso(start_ms), "--end-time", iso(now_ms), "--period", str(hours * 3600),
                     "--statistics", "Sum"]) or {}
        total = sum(d["Sum"] for d in s.get("Datapoints", []))
        if total:
            print(f"  {n:70} {total:>12.0f}")
    if not names:
        print("  (no metrics found)")

    def errors(group, pattern):
        # Most recent errors, grouped by message (timestamps and thread names stripped), newest last.
        r = try_aws(["logs", "filter-log-events", "--log-group-name", group, "--start-time", str(start_ms),
                     "--filter-pattern", pattern, "--max-items", "2000"]) or {}
        evs = r.get("events", [])
        groups = {}
        for e in evs:
            msg = e["message"].strip().replace("\n", " ")
            key = re.sub(r"^\S+ \[[^\]]*\] ", "", msg)[:300]
            g = groups.setdefault(key, {"count": 0, "first": e["timestamp"], "last": e["timestamp"], "msg": msg})
            g["count"] += 1
            g["last"] = max(g["last"], e["timestamp"])
        fmt = lambda ms: dt.datetime.fromtimestamp(ms / 1000, dt.timezone.utc).strftime("%H:%M:%S")
        for g in sorted(groups.values(), key=lambda g: g["last"])[-10:]:
            print(f"  [{g['count']}x, {fmt(g['first'])}-{fmt(g['last'])} UTC] {g['msg'][:600]}")
        if not evs:
            print("  (none)")

    section(f"5. Pipeline log errors ({po['PipelineLogGroup']})")
    errors(po["PipelineLogGroup"], "?ERROR ?WARN ?Exception ?Failed")
    section(f"6. Collector log errors ({po['CollectorLogGroup']})")
    errors(po["CollectorLogGroup"], "?error ?Error ?failed ?Failed")


COMMANDS = {
    "outputs": cmd_outputs, "validate-pipeline": cmd_validate_pipeline, "bootstrap": cmd_bootstrap,
    "sync-kiro-secrets": cmd_sync_kiro_secrets, "kiro-console": cmd_kiro_console, "simulate": cmd_simulate,
    "csv-backfill": cmd_csv_backfill, "verify": cmd_verify, "delete-sim-data": cmd_delete_sim_data,
    "diagnose": cmd_diagnose, "restart-pipeline": cmd_restart_pipeline,
    "refresh-index-patterns": cmd_refresh_index_patterns, "recreate-indices": cmd_recreate_indices,
}

if __name__ == "__main__":
    if len(sys.argv) < 2 or sys.argv[1] not in COMMANDS:
        print(__doc__)
        sys.exit(2)
    COMMANDS[sys.argv[1]](sys.argv[2:])
