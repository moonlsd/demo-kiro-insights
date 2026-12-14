"""Kiro Insights PoC - CSV backfill bridge (AWS Lambda, Python 3.13, standard library + boto3).

Kiro writes a daily CSV user activity report to S3 at 02:00 UTC. This function converts each
report row into the same OpenTelemetry datapoints that Kiro's daily OpenTelemetry export sends
(kiro.daily.*, same attributes), and posts them to the collector with the metrics export's own
secret (endpoint + bearer token).

Because the collector derives a deterministic document ID from (date, user, client, metric,
breakdown), a CSV row that duplicates an OpenTelemetry datapoint overwrites it with the same
value, and a row for a day the OpenTelemetry export missed fills the gap.

Triggers:
  * S3 ObjectCreated on <prefix>AWSLogs/.../KiroLogs/user_report/...csv
  * Manual backfill: {"backfill": {"date": "2026-11-20"}}  (or {"backfill": {}} for all reports)

Environment:
  METRICS_SECRET_ARN  ARN of kiro-insights/otel-metrics (the secret Kiro uses)
  CSV_PREFIX          prefix that Kiro writes under, default "kiro/"
"""
from __future__ import annotations

import csv
import datetime as dt
import io
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request

# Static columns -> (metric, kind). Kind "sum" or "gauge".
STATIC = {
    "Credits_Used": ("kiro.daily.credits", "sum"),
    "Overage_Credits_Used": ("kiro.daily.overage_credits", "sum"),
    "Total_Messages": ("kiro.daily.messages", "sum"),
    "Chat_Conversations": ("kiro.daily.conversations", "sum"),
    "Requests_With_Tools": ("kiro.daily.requests_with_tools", "sum"),
    "Answers_Cut_Off": ("kiro.daily.answers_cut_off", "sum"),
    "Avg_Response_Ms": ("kiro.daily.avg_response_ms", "gauge"),
}
IDENTITY = {"Date", "UserId", "Client_Type", "Overage_Cap", "Overage_Enabled", "ProfileId",
            "Subscription_Tier", "New_User", "User_Email", "Usage_Limit", "Client_Version"}

# Dynamic column suffixes, longest first: suffix -> (metric, kind, attribute, value transform)
UPPER = str.upper
SAME = lambda s: s  # noqa: E731
MODEL = lambda s: s.replace("_", "-")  # noqa: E731  CSV turns "-" into "_" in model names
SUFFIXES = [
    ("_tool_duration_by_kind_ms_avg_client", "kiro.daily.tool_duration_by_kind_ms_avg_client", "gauge", "kiro.tool.kind", UPPER),
    ("_tool_calls_by_agent_mode_client", "kiro.daily.tool_calls_by_agent_mode_client", "sum", "kiro.tool.agent_mode", UPPER),
    ("_mcp_server_duration_ms_avg_client", "kiro.daily.mcp_server_duration_ms_avg_client", "gauge", "kiro.mcp.server", SAME),
    ("_tool_calls_by_outcome_client", "kiro.daily.tool_calls_by_outcome_client", "sum", "kiro.tool.outcome", UPPER),
    ("_tool_errors_by_type_client", "kiro.daily.tool_errors_by_type_client", "sum", "kiro.error.type", SAME),
    ("_tool_calls_by_kind_client", "kiro.daily.tool_calls_by_kind_client", "sum", "kiro.tool.kind", UPPER),
    ("_tool_duration_ms_avg_client", "kiro.daily.tool_duration_ms_avg_client", "gauge", "kiro.tool.name", SAME),
    ("_mcp_server_errors_client", "kiro.daily.mcp_server_errors_client", "sum", "kiro.mcp.server", SAME),
    ("_mcp_server_calls_client", "kiro.daily.mcp_server_calls_client", "sum", "kiro.mcp.server", SAME),
    ("_tool_errors_client", "kiro.daily.tool_errors_client", "sum", "kiro.tool.name", SAME),
    ("_tool_calls_client", "kiro.daily.tool_calls_client", "sum", "kiro.tool.name", SAME),
    ("_skill_calls_client", "kiro.daily.skill_calls_client", "sum", "kiro.skill.name", SAME),
    ("_tool_calls", "kiro.daily.tool_calls", "sum", "kiro.tool.name", SAME),
    ("_messages", "kiro.daily.model_messages", "sum", "kiro.model.name", MODEL),
    ("_credits", "kiro.daily.model_credits", "sum", "kiro.model.name", MODEL),
]
ROWS_PER_REQUEST = 100


# ---------------------------------------------------------------- conversion (pure, unit-tested)

def _attr(key, value):
    if isinstance(value, bool):
        v = {"boolValue": value}
    elif isinstance(value, int):
        v = {"intValue": str(value)}
    elif isinstance(value, float):
        v = {"doubleValue": value}
    else:
        v = {"stringValue": str(value)}
    return {"key": key, "value": v}


def _num(s):
    s = (s or "").strip()
    if not s:
        return None
    try:
        return float(s)
    except ValueError:
        return None


def _bool(s):
    return (s or "").strip().lower() == "true"


def _classify(column):
    if column in STATIC or column in IDENTITY:
        return None
    for suffix, metric, kind, attr, fn in SUFFIXES:
        if column.endswith(suffix) and len(column) > len(suffix):
            return metric, kind, attr, fn(column[: -len(suffix)])
    return None


def rows_to_otlp(rows, fallback_account=""):
    """Converts CSV rows (dicts keyed by header) into a list of OTLP/JSON ExportMetricsServiceRequest payloads."""
    rows = list(rows)
    payloads = []
    for start in range(0, len(rows), ROWS_PER_REQUEST):
        by_resource = {}   # profile arn -> {metric name -> (kind, [datapoints])}
        for row in rows[start:start + ROWS_PER_REQUEST]:
            date = (row.get("Date") or "").strip()[:10]
            user = (row.get("UserId") or "").strip()
            if not date or not user:
                continue
            day = dt.datetime.strptime(date, "%Y-%m-%d").replace(tzinfo=dt.timezone.utc)
            t0 = str(int(day.timestamp()) * 1_000_000_000)
            t1 = str((int(day.timestamp()) + 86400) * 1_000_000_000 - 1)
            base = [
                _attr("kiro.user.id", user),
                _attr("kiro.client.type", (row.get("Client_Type") or "").strip()),
                _attr("kiro.user.new", _bool(row.get("New_User"))),
                _attr("date", date),
            ]
            if (row.get("User_Email") or "").strip():
                base.append(_attr("kiro.user.email", row["User_Email"].strip()))
            if (row.get("Subscription_Tier") or "").strip():
                base.append(_attr("kiro.subscription.tier", row["Subscription_Tier"].strip()))
            limit = _num(row.get("Usage_Limit"))
            if limit is not None:
                base.append(_attr("kiro.usage.limit", int(limit)))
            if (row.get("Overage_Enabled") or "").strip():
                base.append(_attr("kiro.overage.enabled", _bool(row.get("Overage_Enabled"))))
            cap = _num(row.get("Overage_Cap"))
            if cap is not None:
                base.append(_attr("kiro.overage.cap", float(cap)))

            profile = (row.get("ProfileId") or "").strip()
            metrics = by_resource.setdefault(profile, {})

            def add(name, kind, value, extra=None):
                attrs = list(base) + ([_attr(*extra)] if extra else [])
                metrics.setdefault(name, (kind, []))[1].append(
                    {"startTimeUnixNano": t0, "timeUnixNano": t1, "asDouble": float(value), "attributes": attrs})

            for col, (name, kind) in STATIC.items():
                v = _num(row.get(col))
                if v is None or (kind == "gauge" and v == 0):
                    continue   # Avg_Response_Ms is 0 when the user had no timed requests; OTel sends nothing then
                add(name, kind, v)
            for version in filter(None, ((row.get("Client_Version") or "").split(";"))):
                add("kiro.daily.client_version_seen", "sum", 1, ("kiro.client.version", version.strip()))
            for col, raw in row.items():
                c = _classify(col or "")
                if not c:
                    continue
                v = _num(raw)
                if not v:   # 0 means "not used that day"; OTel sends no datapoint
                    continue
                name, kind, attr, label = c
                add(name, kind, v, (attr, label))

        for profile, metrics in by_resource.items():
            account, pid = fallback_account, profile
            if profile.startswith("arn:"):
                parts = profile.split(":")
                account = parts[4] if len(parts) > 4 else fallback_account
                pid = profile.rsplit("/", 1)[-1]
            resource = {"attributes": [
                _attr("service.name", "kiro-enterprise"),
                _attr("kiro.profile.arn", profile),
                _attr("kiro.profile.id", pid),
                _attr("kiro.account.id", account),
            ]}
            out = []
            for name, (kind, points) in metrics.items():
                if kind == "sum":
                    out.append({"name": name, "sum": {"aggregationTemporality": 1, "isMonotonic": True, "dataPoints": points}})
                else:
                    out.append({"name": name, "gauge": {"dataPoints": points}})
            payloads.append({"resourceMetrics": [{"resource": resource, "scopeMetrics": [
                {"scope": {"name": "kiro-insights.csv-bridge"}, "metrics": out}]}]})
    return payloads


def csv_text_to_otlp(text, fallback_account=""):
    return rows_to_otlp(csv.DictReader(io.StringIO(text)), fallback_account)


# ---------------------------------------------------------------- IO

def _endpoint_and_headers(secret_json):
    s = json.loads(secret_json)
    endpoint = s["OTEL_EXPORTER_OTLP_ENDPOINT"].rstrip("/")
    if not endpoint.endswith("/v1/metrics"):
        endpoint += "/v1/metrics"
    headers = {"Content-Type": "application/json"}
    for pair in filter(None, s.get("OTEL_EXPORTER_OTLP_HEADERS", "").split(",")):
        k, _, v = pair.partition("=")
        headers[k.strip()] = v.strip()
    return endpoint, headers


def post(endpoint, headers, payload, attempts=4):
    body = json.dumps(payload).encode()
    for i in range(attempts):
        try:
            req = urllib.request.Request(endpoint, data=body, headers=headers, method="POST")
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.status
        except urllib.error.HTTPError as e:
            if e.code < 500 and e.code != 429:
                raise RuntimeError(f"collector rejected request: HTTP {e.code} {e.read()[:200]!r}")
        except urllib.error.URLError:
            pass
        time.sleep(2 ** i)
    raise RuntimeError("collector unreachable after retries")


def _is_report(key, prefix):
    return key.startswith(prefix) and "/KiroLogs/user_report/" in key and key.endswith(".csv")


def handler(event, _context):
    import boto3  # available in the Lambda runtime

    prefix = os.environ.get("CSV_PREFIX", "kiro/")
    s3 = boto3.client("s3")
    secret = boto3.client("secretsmanager").get_secret_value(SecretId=os.environ["METRICS_SECRET_ARN"])["SecretString"]
    endpoint, headers = _endpoint_and_headers(secret)

    targets = []
    for rec in event.get("Records", []):
        b = rec["s3"]["bucket"]["name"]
        k = urllib.parse.unquote_plus(rec["s3"]["object"]["key"])
        if _is_report(k, prefix):
            targets.append((b, k))
    if "backfill" in event:
        bucket = os.environ["CSV_BUCKET"]
        date = (event["backfill"] or {}).get("date")
        day_path = "/" + date.replace("-", "/") + "/" if date else ""
        for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix + "AWSLogs/"):
            for o in page.get("Contents", []):
                if _is_report(o["Key"], prefix) and day_path in o["Key"]:
                    targets.append((bucket, o["Key"]))

    files = points = 0
    for bucket, key in targets:
        account = key.split("/AWSLogs/", 1)[1].split("/", 1)[0] if "/AWSLogs/" in key else ""
        text = s3.get_object(Bucket=bucket, Key=key)["Body"].read().decode("utf-8-sig")
        for payload in csv_text_to_otlp(text, account):
            points += sum(len(m.get("sum", m.get("gauge"))["dataPoints"])
                          for m in payload["resourceMetrics"][0]["scopeMetrics"][0]["metrics"])
            post(endpoint, headers, payload)
        files += 1
        print(json.dumps({"processed": key}))
    result = {"files": files, "datapoints": points}
    print(json.dumps(result))
    return result
