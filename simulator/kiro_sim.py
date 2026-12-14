#!/usr/bin/env python3
"""Kiro Enterprise OpenTelemetry simulator (PoC demo and testing).

Sends synthetic data shaped like Kiro's two OpenTelemetry exports:
  * daily metrics  (kiro.daily.*)      -> POST <endpoint>/v1/metrics
  * real-time events (kiro.chat.message, kiro.tool.call) -> POST <endpoint>/v1/logs

Uses OTLP/HTTP with JSON encoding and only the Python standard library.
Kiro itself sends protobuf; the collector accepts both encodings and
produces the same internal data, so the downstream path is identical.

Synthetic data is marked so it can be deleted later:
  user emails end with @example.com, kiro.profile.id = "sim-profile".

Examples:
  # 14 days of daily metrics for 25 users, through the deployed endpoint
  python3 kiro_sim.py daily --endpoint https://dxxxx.cloudfront.net --token "$TOKEN" --days 14 --users 25

  # 10 minutes of live events, about 2 requests per second
  python3 kiro_sim.py events --endpoint https://dxxxx.cloudfront.net --token "$TOKEN" --minutes 10 --rate 2

  # Kiro-format CSV reports (same synthetic data as "daily") written under ./out/kiro/AWSLogs/...
  python3 kiro_sim.py csv --days 14 --users 25 --out ./out

  # Daily metrics with one day left out, to demonstrate the CSV backfill
  python3 kiro_sim.py daily ... --skip-day 2026-11-20
"""
from __future__ import annotations

import argparse
import datetime as dt
import gzip
import json
import random
import sys
import time
import urllib.error
import urllib.request
import uuid

PROFILE_ID = "sim-profile"
ACCOUNT_ID = "000000000000"
PROFILE_ARN = f"arn:aws:codewhisperer:us-east-1:{ACCOUNT_ID}:profile/{PROFILE_ID}"

MODELS = ["auto", "claude-sonnet-4-6", "claude-opus-4-6", "claude-haiku-4-5"]
MODEL_WEIGHTS = [0.55, 0.25, 0.12, 0.08]
TOOLS = ["read_file", "fs_write", "execute_bash", "grep_search", "remote_web_search",
         "mcp_jira_search_issues", "mcp_github_create_pr", "invoke_sub_agent"]
MCP_SERVERS = {"mcp_jira_search_issues": "jira", "mcp_github_create_pr": "github"}
SKILLS = ["aws-cdk", "code-review"]
AGENT_MODES = ["VIBE", "SPEC", "PLAN", "AUTONOMOUS"]
TIERS = [("PRO", 1000), ("PRO_PLUS", 2000), ("PRO_MAX", 5000), ("POWER", 10000)]
CLIENT_TYPES = ["KIRO_IDE", "KIRO_CLI", "PLUGIN"]
BREAKDOWN_KEYS = {"kiro.model.name", "kiro.tool.name", "kiro.tool.kind", "kiro.tool.outcome", "kiro.error.type",
                  "kiro.mcp.server", "kiro.skill.name", "kiro.tool.agent_mode", "kiro.client.version"}
CLIENT_VERSIONS = {"KIRO_IDE": ["1.4.2", "1.5.0"], "KIRO_CLI": ["3.2.1", "3.3.0"], "PLUGIN": ["2.1.0"]}


# ---------------------------------------------------------------- helpers

def attr(key, value):
    if isinstance(value, bool):
        v = {"boolValue": value}
    elif isinstance(value, int):
        v = {"intValue": str(value)}
    elif isinstance(value, float):
        v = {"doubleValue": value}
    else:
        v = {"stringValue": str(value)}
    return {"key": key, "value": v}


def attrs(d):
    return [attr(k, v) for k, v in d.items() if v is not None]


def resource():
    return {"attributes": attrs({
        "service.name": "kiro-enterprise",
        "kiro.profile.arn": PROFILE_ARN,
        "kiro.profile.id": PROFILE_ID,
        "kiro.account.id": ACCOUNT_ID,
    })}


def nanos(t: dt.datetime) -> str:
    return str(int(t.timestamp() * 1_000_000_000))


def post(endpoint, path, token, payload, use_gzip):
    body = json.dumps(payload).encode()
    headers = {"Content-Type": "application/json", "Authorization": f"Bearer {token}"}
    if use_gzip:
        body = gzip.compress(body)
        headers["Content-Encoding"] = "gzip"
    req = urllib.request.Request(endpoint.rstrip("/") + path, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status
    except urllib.error.HTTPError as e:
        print(f"HTTP {e.code} from {path}: {e.read()[:300]!r}", file=sys.stderr)
        return e.code


def make_users(n, seed):
    rnd = random.Random(seed)
    users = []
    for i in range(n):
        tier, limit = rnd.choices(TIERS, weights=[0.5, 0.3, 0.15, 0.05])[0]
        clients = ["KIRO_IDE"] + (["KIRO_CLI"] if rnd.random() < 0.5 else []) + (["PLUGIN"] if rnd.random() < 0.1 else [])
        users.append({
            "id": f"sim-{uuid.UUID(int=rnd.getrandbits(128))}",
            "email": f"dev{i:03d}@example.com",
            "tier": tier,
            "limit": limit,
            "overage": rnd.random() < 0.3,
            "activity": rnd.choice([0.15, 0.5, 1.0, 1.0, 1.6, 2.5]),   # relative intensity
            "active_prob": rnd.choice([0.3, 0.6, 0.85, 0.95]),
            "clients": clients,
            "joined_offset": rnd.randint(0, 20),
        })
    return users


# ---------------------------------------------------------------- daily metrics

def sum_metric(name, points):
    return {"name": name, "sum": {"aggregationTemporality": 1, "isMonotonic": True, "dataPoints": points}}


def gauge_metric(name, points):
    return {"name": name, "gauge": {"dataPoints": points}}


def dp(start, end, value, base, extra=None):
    a = dict(base)
    if extra:
        a.update(extra)
    return {"startTimeUnixNano": nanos(start), "timeUnixNano": nanos(end), "asDouble": float(value), "attributes": attrs(a)}


def daily_payload(day: dt.date, users, rnd):
    start = dt.datetime(day.year, day.month, day.day, tzinfo=dt.timezone.utc)
    end = start + dt.timedelta(days=1) - dt.timedelta(microseconds=1)
    m = {}  # metric name -> list of datapoints, plus type

    def add(name, kind, point):
        # Kiro sends no datapoint for a model/tool/... the user didn't use that day.
        if point["asDouble"] == 0 and any(x["key"] in BREAKDOWN_KEYS for x in point["attributes"]):
            return
        m.setdefault(name, (kind, []))[1].append(point)

    weekday_factor = 0.35 if day.weekday() >= 5 else 1.0
    for u in users:
        if rnd.random() > u["active_prob"] * weekday_factor:
            continue
        for ct in u["clients"]:
            share = 1.0 if ct == "KIRO_IDE" else 0.4
            base = {
                "kiro.user.id": u["id"], "kiro.client.type": ct, "kiro.user.new": False,
                "date": day.isoformat(), "kiro.user.email": u["email"],
                "kiro.subscription.tier": u["tier"], "kiro.usage.limit": u["limit"],
                "kiro.overage.enabled": u["overage"],
                "kiro.overage.cap": float(u["limit"] * 1.5 if u["overage"] else u["limit"]),
            }
            messages = max(1, int(rnd.gauss(60, 20) * u["activity"] * share))
            conversations = max(1, messages // rnd.randint(6, 14))
            credits = round(messages * rnd.uniform(0.6, 1.4) * (u["limit"] / 2000), 2)
            overage = round(credits * 0.15, 2) if u["overage"] and u["activity"] > 1.5 else 0.0
            add("kiro.daily.credits", "sum", dp(start, end, credits, base))
            add("kiro.daily.overage_credits", "sum", dp(start, end, overage, base))
            add("kiro.daily.messages", "sum", dp(start, end, messages, base))
            add("kiro.daily.conversations", "sum", dp(start, end, conversations, base))
            add("kiro.daily.answers_cut_off", "sum", dp(start, end, rnd.randint(0, 2), base))
            add("kiro.daily.avg_response_ms", "gauge", dp(start, end, rnd.randint(3500, 14000), base))

            # model split
            remaining_m, remaining_c = messages, credits
            for i, model in enumerate(MODELS):
                if i == len(MODELS) - 1:
                    mm, mc = remaining_m, remaining_c
                else:
                    mm = int(messages * MODEL_WEIGHTS[i] * rnd.uniform(0.7, 1.3))
                    mm = min(mm, remaining_m)
                    mc = round(min(remaining_c, credits * MODEL_WEIGHTS[i] * rnd.uniform(0.7, 1.3)), 2)
                remaining_m -= mm
                remaining_c = round(remaining_c - mc, 2)
                if mm > 0:
                    add("kiro.daily.model_messages", "sum", dp(start, end, mm, base, {"kiro.model.name": model}))
                if mc > 0:
                    add("kiro.daily.model_credits", "sum", dp(start, end, mc, base, {"kiro.model.name": model}))

            # tools
            requests_with_tools = int(messages * 0.6)
            add("kiro.daily.requests_with_tools", "sum", dp(start, end, requests_with_tools, base))
            total_calls, errors_total = 0, 0
            kind_counts = {"BUILTIN": 0, "MCP": 0, "SKILL": 0}
            for tool in TOOLS:
                calls = int(rnd.expovariate(1 / 12) * u["activity"] * share)
                if calls == 0:
                    continue
                errors = sum(1 for _ in range(calls) if rnd.random() < (0.12 if tool.startswith("mcp_") else 0.03))
                total_calls += calls
                errors_total += errors
                add("kiro.daily.tool_calls", "sum", dp(start, end, calls, base, {"kiro.tool.name": tool}))
                add("kiro.daily.tool_calls_client", "sum", dp(start, end, calls, base, {"kiro.tool.name": tool}))
                if errors:
                    add("kiro.daily.tool_errors_client", "sum", dp(start, end, errors, base, {"kiro.tool.name": tool}))
                add("kiro.daily.tool_duration_ms_avg_client", "gauge", dp(start, end, rnd.randint(40, 4000), base, {"kiro.tool.name": tool}))
                if tool in MCP_SERVERS:
                    kind_counts["MCP"] += calls
                    srv = MCP_SERVERS[tool]
                    add("kiro.daily.mcp_server_calls_client", "sum", dp(start, end, calls, base, {"kiro.mcp.server": srv}))
                    if errors:
                        add("kiro.daily.mcp_server_errors_client", "sum", dp(start, end, errors, base, {"kiro.mcp.server": srv}))
                    add("kiro.daily.mcp_server_duration_ms_avg_client", "gauge", dp(start, end, rnd.randint(300, 3000), base, {"kiro.mcp.server": srv}))
                else:
                    kind_counts["BUILTIN"] += calls
            skill_loads = rnd.randint(0, 3)
            if skill_loads:
                kind_counts["SKILL"] += skill_loads
                add("kiro.daily.skill_calls_client", "sum", dp(start, end, skill_loads, base, {"kiro.skill.name": rnd.choice(SKILLS)}))
            for kind, c in kind_counts.items():
                if c:
                    add("kiro.daily.tool_calls_by_kind_client", "sum", dp(start, end, c, base, {"kiro.tool.kind": kind}))
            if total_calls:
                aborts = int(total_calls * 0.02)
                add("kiro.daily.tool_calls_by_outcome_client", "sum", dp(start, end, total_calls - errors_total - aborts, base, {"kiro.tool.outcome": "COMPLETED"}))
                if errors_total:
                    add("kiro.daily.tool_calls_by_outcome_client", "sum", dp(start, end, errors_total, base, {"kiro.tool.outcome": "ERROR"}))
                    add("kiro.daily.tool_errors_by_type_client", "sum", dp(start, end, errors_total, base, {"kiro.error.type": rnd.choice(["TIMEOUT", "TOOL_ERROR"])}))
                if aborts:
                    add("kiro.daily.tool_calls_by_outcome_client", "sum", dp(start, end, aborts, base, {"kiro.tool.outcome": "ABORT"}))
                spec_share = rnd.uniform(0.1, 0.5)
                add("kiro.daily.tool_calls_by_agent_mode_client", "sum", dp(start, end, int(total_calls * (1 - spec_share)), base, {"kiro.tool.agent_mode": "VIBE"}))
                add("kiro.daily.tool_calls_by_agent_mode_client", "sum", dp(start, end, int(total_calls * spec_share), base, {"kiro.tool.agent_mode": "SPEC"}))
            add("kiro.daily.client_version_seen", "sum", dp(start, end, 1, base, {"kiro.client.version": rnd.choice(CLIENT_VERSIONS[ct])}))

    metrics = []
    for name, (kind, points) in m.items():
        metrics.append(sum_metric(name, points) if kind == "sum" else gauge_metric(name, points))
    return {"resourceMetrics": [{"resource": resource(), "scopeMetrics": [{"scope": {"name": "kiro.enterprise.daily"}, "metrics": metrics}]}]}


def cmd_daily(a):
    users = make_users(a.users, a.seed)
    today = dt.datetime.now(dt.timezone.utc).date()
    for offset in range(a.days, 0, -1):
        day = today - dt.timedelta(days=offset)
        if day.isoformat() in (a.skip_day or []):
            print(f"{day} skipped (--skip-day)")
            continue
        rnd = random.Random(f"{a.seed}-{day.isoformat()}")   # deterministic per day: re-sending is idempotent
        payload = daily_payload(day, users, rnd)
        n = sum(len(mm.get("sum", mm.get("gauge"))["dataPoints"]) for mm in payload["resourceMetrics"][0]["scopeMetrics"][0]["metrics"])
        status = post(a.endpoint, "/v1/metrics", a.token, payload, a.gzip)
        print(f"{day} datapoints={n} -> HTTP {status}")
        if status >= 300:
            return 1
    return 0


# ---------------------------------------------------------------- Kiro-format CSV (same data as daily)

CSV_STATIC = {"kiro.daily.credits": "Credits_Used", "kiro.daily.overage_credits": "Overage_Credits_Used",
              "kiro.daily.messages": "Total_Messages", "kiro.daily.conversations": "Chat_Conversations"}
CSV_REQUEST = {"kiro.daily.requests_with_tools": "Requests_With_Tools", "kiro.daily.answers_cut_off": "Answers_Cut_Off",
               "kiro.daily.avg_response_ms": "Avg_Response_Ms"}
CSV_DYNAMIC = {  # metric -> (attribute, column suffix, label transform)
    "kiro.daily.model_messages": ("kiro.model.name", "_messages", lambda v: v.replace("-", "_")),
    "kiro.daily.model_credits": ("kiro.model.name", "_credits", lambda v: v.replace("-", "_")),
    "kiro.daily.tool_calls": ("kiro.tool.name", "_tool_calls", str),
    "kiro.daily.tool_calls_client": ("kiro.tool.name", "_tool_calls_client", str),
    "kiro.daily.tool_errors_client": ("kiro.tool.name", "_tool_errors_client", str),
    "kiro.daily.tool_duration_ms_avg_client": ("kiro.tool.name", "_tool_duration_ms_avg_client", str),
    "kiro.daily.tool_calls_by_kind_client": ("kiro.tool.kind", "_tool_calls_by_kind_client", str.lower),
    "kiro.daily.tool_duration_by_kind_ms_avg_client": ("kiro.tool.kind", "_tool_duration_by_kind_ms_avg_client", str.lower),
    "kiro.daily.tool_calls_by_outcome_client": ("kiro.tool.outcome", "_tool_calls_by_outcome_client", str.lower),
    "kiro.daily.tool_errors_by_type_client": ("kiro.error.type", "_tool_errors_by_type_client", str),
    "kiro.daily.mcp_server_calls_client": ("kiro.mcp.server", "_mcp_server_calls_client", str),
    "kiro.daily.mcp_server_errors_client": ("kiro.mcp.server", "_mcp_server_errors_client", str),
    "kiro.daily.mcp_server_duration_ms_avg_client": ("kiro.mcp.server", "_mcp_server_duration_ms_avg_client", str),
    "kiro.daily.skill_calls_client": ("kiro.skill.name", "_skill_calls_client", str),
    "kiro.daily.tool_calls_by_agent_mode_client": ("kiro.tool.agent_mode", "_tool_calls_by_agent_mode_client", str.lower),
}


def _fmt(v):
    return str(int(v)) if float(v).is_integer() else repr(float(v))


def payload_to_csv_rows(payload):
    """Inverse of Kiro's mapping: OTLP daily payload -> {client_type: [row dict]} in the CSV report layout."""
    rows = {}
    for mm in payload["resourceMetrics"][0]["scopeMetrics"][0]["metrics"]:
        name = mm["name"]
        for p in mm.get("sum", mm.get("gauge"))["dataPoints"]:
            a = {x["key"]: list(x["value"].values())[0] for x in p["attributes"]}
            key = (a["kiro.user.id"], a["kiro.client.type"])
            row = rows.get(key)
            if row is None:
                row = rows[key] = {
                    "Date": a["date"], "UserId": a["kiro.user.id"], "Client_Type": a["kiro.client.type"],
                    "Overage_Cap": _fmt(a["kiro.overage.cap"]), "Overage_Enabled": str(a["kiro.overage.enabled"]).lower(),
                    "ProfileId": PROFILE_ARN, "Subscription_Tier": a["kiro.subscription.tier"],
                    "New_User": str(a["kiro.user.new"]).lower(), "User_Email": a.get("kiro.user.email", ""),
                    "Usage_Limit": str(a["kiro.usage.limit"]), "Client_Version": "",
                }
            v = p["asDouble"]
            if name in CSV_STATIC:
                row[CSV_STATIC[name]] = _fmt(v)
            elif name in CSV_REQUEST:
                row[CSV_REQUEST[name]] = _fmt(v)
            elif name == "kiro.daily.client_version_seen":
                row["Client_Version"] = ";".join(filter(None, [row["Client_Version"], a["kiro.client.version"]]))
            elif name in CSV_DYNAMIC:
                attr, suffix, fn = CSV_DYNAMIC[name]
                row[fn(a[attr]) + suffix] = _fmt(v)
    by_client = {}
    for (_, ct), row in rows.items():
        by_client.setdefault(ct, []).append(row)
    return by_client


def write_csv_reports(day, payload, out_dir):
    import csv
    import os
    paths = []
    static = ["Date", "UserId", "Client_Type", "Chat_Conversations", "Credits_Used", "Overage_Cap", "Overage_Credits_Used",
              "Overage_Enabled", "ProfileId", "Subscription_Tier", "Total_Messages", "New_User", "User_Email", "Usage_Limit"]
    tail = ["Client_Version", "Requests_With_Tools", "Answers_Cut_Off", "Avg_Response_Ms"]
    for ct, rows in payload_to_csv_rows(payload).items():
        dynamic = sorted({k for r in rows for k in r} - set(static) - set(tail))
        header = static + dynamic + tail
        d = os.path.join(out_dir, "kiro", "AWSLogs", ACCOUNT_ID, "KiroLogs", "user_report", "us-east-1",
                         f"{day:%Y}", f"{day:%m}", f"{day:%d}", "00")
        os.makedirs(d, exist_ok=True)
        path = os.path.join(d, f"{ct}_{ACCOUNT_ID}_user_report_{day:%Y%m%d}020000.csv")
        with open(path, "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=header, restval="0")
            w.writeheader()
            for r in rows:
                w.writerow(r)
        paths.append(path)
    return paths


def cmd_csv(a):
    users = make_users(a.users, a.seed)
    today = dt.datetime.now(dt.timezone.utc).date()
    days = [dt.date.fromisoformat(d) for d in a.only_day] if a.only_day else \
        [today - dt.timedelta(days=o) for o in range(a.days, 0, -1)]
    for day in days:
        payload = daily_payload(day, users, random.Random(f"{a.seed}-{day.isoformat()}"))
        for p in write_csv_reports(day, payload, a.out):
            print(p)
    return 0


# ---------------------------------------------------------------- real-time events

def log_record(event_name, t, attributes):
    a = {"kiro.event.name": event_name}
    a.update(attributes)
    return {
        "timeUnixNano": nanos(t), "observedTimeUnixNano": nanos(dt.datetime.now(dt.timezone.utc)),
        "severityNumber": 9, "severityText": "INFO", "eventName": event_name,
        "body": {"stringValue": "kiro.enterprise.event"}, "attributes": attrs(a),
    }


def one_request(u, rnd, now):
    ct = rnd.choice(u["clients"])
    model = rnd.choices(MODELS, weights=MODEL_WEIGHTS)[0]
    msg_id = str(uuid.uuid4())
    conv = f"conv-{u['id'][-8:]}-{rnd.randint(1, 5)}"
    tools = {}
    for _ in range(rnd.choice([0, 0, 1, 2, 3, 5])):
        t = rnd.choice(TOOLS)
        tools[t] = tools.get(t, 0) + 1
    duration = int(rnd.lognormvariate(8.7, 0.5))
    mode = rnd.choices(AGENT_MODES, weights=[0.6, 0.25, 0.1, 0.05])[0]
    chat = log_record("kiro.chat.message", now, {
        "kiro.message.id": msg_id, "kiro.user.id": u["id"], "kiro.user.email": u["email"],
        "kiro.client.type": ct, "kiro.client.version": rnd.choice(CLIENT_VERSIONS[ct]),
        "kiro.model.name": model, "kiro.conversation.id": conv, "kiro.root_conversation_id": conv,
        "kiro.agent_mode": mode, "kiro.credits.used": round(rnd.uniform(0.2, 3.0), 3),
        "kiro.credits.overage": 0.0, "kiro.tool_call_count": sum(tools.values()),
        "kiro.tool_calls": json.dumps(tools) if tools else None,
        "kiro.request.subagent": rnd.random() < 0.1, "kiro.answer.cut_off": rnd.random() < 0.02,
        "kiro.response.duration_ms": duration, "kiro.subscription.tier": u["tier"],
        "kiro.usage.limit": u["limit"], "kiro.overage.enabled": u["overage"],
    })
    tool_events = []
    for t, c in tools.items():
        for _ in range(c):
            fail = rnd.random() < (0.12 if t.startswith("mcp_") else 0.03)
            outcome = "ERROR" if fail else ("ABORT" if rnd.random() < 0.02 else "COMPLETED")
            ta = {
                "kiro.tool.use.id": str(uuid.uuid4()), "kiro.message.id": msg_id, "kiro.user.id": u["id"],
                "kiro.conversation.id": conv, "kiro.client.type": ct, "kiro.tool.name": t,
                "kiro.tool.kind": "MCP" if t in MCP_SERVERS else "BUILTIN", "kiro.tool.outcome": outcome,
                "kiro.tool.duration_ms": rnd.randint(30, 5000), "kiro.tool.agent_mode": mode,
                "kiro.error.type": "TOOL_ERROR" if fail else None,
                "kiro.mcp.server": MCP_SERVERS.get(t), "kiro.source": "CLIENT",
            }
            tool_events.append(log_record("kiro.tool.call", now + dt.timedelta(milliseconds=rnd.randint(100, 3000)), ta))
    return chat, tool_events


def logs_payload(records):
    return {"resourceLogs": [{"resource": resource(), "scopeLogs": [{"scope": {"name": "kiro.enterprise.events"}, "logRecords": records}]}]}


def cmd_events(a):
    users = make_users(a.users, a.seed)
    rnd = random.Random()
    deadline = time.time() + a.minutes * 60
    sent_chat = sent_tool = 0
    while time.time() < deadline:
        now = dt.datetime.now(dt.timezone.utc)
        chats, tools = [], []
        for _ in range(max(1, int(rnd.expovariate(1 / max(a.rate * 5, 0.1))))):
            c, t = one_request(rnd.choice(users), rnd, now)
            chats.append(c)
            tools.extend(t)
        # Kiro sends chat and tool events in separate deliveries
        if post(a.endpoint, "/v1/logs", a.token, logs_payload(chats), True) >= 300:
            return 1
        if tools and post(a.endpoint, "/v1/logs", a.token, logs_payload(tools), True) >= 300:
            return 1
        sent_chat += len(chats)
        sent_tool += len(tools)
        print(f"{now:%H:%M:%S} chat={len(chats)} tool={len(tools)} total chat={sent_chat} tool={sent_tool}")
        time.sleep(5)
    return 0


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("mode", choices=["daily", "events", "csv"])
    p.add_argument("--endpoint", default="http://localhost:4318")
    p.add_argument("--token", help="bearer token (daily, events)")
    p.add_argument("--users", type=int, default=25)
    p.add_argument("--seed", default="kiro-poc")
    p.add_argument("--days", type=int, default=14, help="daily: number of past days to send, ending yesterday")
    p.add_argument("--gzip", action="store_true", help="daily: gzip the request body")
    p.add_argument("--skip-day", action="append", help="daily: YYYY-MM-DD to leave out (repeatable)")
    p.add_argument("--only-day", action="append", help="csv: YYYY-MM-DD to write (repeatable; default: --days)")
    p.add_argument("--out", default="./kiro-csv", help="csv: output directory")
    p.add_argument("--minutes", type=float, default=5, help="events: how long to run")
    p.add_argument("--rate", type=float, default=1.0, help="events: average LLM requests per second")
    a = p.parse_args()
    if a.mode in ("daily", "events") and not a.token:
        p.error("--token is required for daily and events")
    sys.exit({"daily": cmd_daily, "events": cmd_events, "csv": cmd_csv}[a.mode](a))


if __name__ == "__main__":
    main()
