#!/usr/bin/env python3
"""Builds the OpenSearch Dashboards saved objects for the Kiro Insights PoC.

Output: kiro-insights.ndjson (index patterns, visualizations, dashboards).
Import with scripts/kiro_poc.py bootstrap, or manually in
Dashboards Management > Saved objects > Import.

Run again after editing this file:  python3 build_saved_objects.py
"""
from __future__ import annotations

import json
import os

OSD_VERSION = "2.19.0"
DAILY, CHAT, TOOL = "kiro-daily", "kiro-events-chat", "kiro-events-tool"
objects: list[dict] = []


# ------------------------------------------------------------------ index patterns

def index_pattern(pid, title, time_field):
    objects.append({
        "type": "index-pattern", "id": pid,
        "attributes": {"title": title, "timeFieldName": time_field},
        "references": [], "migrationVersion": {"index-pattern": "7.6.0"},
    })


index_pattern(DAILY, "kiro-daily-*", "activity_date")
index_pattern(CHAT, "kiro-events-chat-*", "event_time")
index_pattern(TOOL, "kiro-events-tool-*", "event_time")


# ------------------------------------------------------------------ agg helpers

def m_sum(field, label, aid="1"):
    return {"id": aid, "enabled": True, "type": "sum", "schema": "metric", "params": {"field": field, "customLabel": label}}


def m_card(field, label, aid="1"):
    return {"id": aid, "enabled": True, "type": "cardinality", "schema": "metric", "params": {"field": field, "customLabel": label}}


def m_count(label, aid="1"):
    return {"id": aid, "enabled": True, "type": "count", "schema": "metric", "params": {"customLabel": label}}


def m_max(field, label, aid):
    return {"id": aid, "enabled": True, "type": "max", "schema": "metric", "params": {"field": field, "customLabel": label}}


def m_avg(field, label, aid="1"):
    return {"id": aid, "enabled": True, "type": "avg", "schema": "metric", "params": {"field": field, "customLabel": label}}


def m_pct(field, label, percents, aid="1"):
    return {"id": aid, "enabled": True, "type": "percentiles", "schema": "metric",
            "params": {"field": field, "percents": percents, "customLabel": label}}


def b_date(field, interval, aid="2"):
    return {"id": aid, "enabled": True, "type": "date_histogram", "schema": "segment",
            "params": {"field": field, "useNormalizedOpenSearchInterval": True, "interval": interval,
                       "drop_partials": False, "min_doc_count": 1, "extended_bounds": {}}}


def b_terms(field, schema, size=10, label=None, aid="3", order_by="1"):
    p = {"field": field, "orderBy": order_by, "order": "desc", "size": size, "otherBucket": False,
         "otherBucketLabel": "Other", "missingBucket": False, "missingBucketLabel": "Missing"}
    if label:
        p["customLabel"] = label
    return {"id": aid, "enabled": True, "type": "terms", "schema": schema, "params": p}


# ------------------------------------------------------------------ visualization builders

def _vis(vid, title, vtype, params, aggs, index, query):
    search = {"query": {"query": query, "language": "kuery"}, "filter": []}
    refs = []
    if index:
        search["indexRefName"] = "kibanaSavedObjectMeta.searchSourceJSON.index"
        refs = [{"name": "kibanaSavedObjectMeta.searchSourceJSON.index", "type": "index-pattern", "id": index}]
    objects.append({
        "type": "visualization", "id": vid,
        "attributes": {
            "title": title, "description": "", "version": 1, "uiStateJSON": "{}",
            "visState": json.dumps({"title": title, "type": vtype, "params": params, "aggs": aggs}),
            "kibanaSavedObjectMeta": {"searchSourceJSON": json.dumps(search)},
        },
        "references": refs, "migrationVersion": {"visualization": "7.10.0"},
    })
    return vid


def metric(vid, title, index, query, agg):
    params = {"addTooltip": True, "addLegend": False, "type": "metric",
              "metric": {"percentageMode": False, "useRanges": False, "colorSchema": "Green to Red",
                         "metricColorMode": "None", "colorsRange": [{"from": 0, "to": 10000}],
                         "labels": {"show": True}, "invertColors": False,
                         "style": {"bgFill": "#000", "bgColor": False, "labelColor": False, "subText": "", "fontSize": 36}}}
    return _vis(vid, title, "metric", params, [agg], index, query)


def xy(vid, title, index, query, metric_aggs, date_agg, split=None, chart="histogram", mode="stacked", y_title=""):
    series = [{"show": True, "type": chart, "mode": mode, "data": {"label": a["params"].get("customLabel", ""), "id": a["id"]},
               "valueAxis": "ValueAxis-1", "drawLinesBetweenPoints": True, "lineWidth": 2, "showCircles": True}
              for a in metric_aggs]
    params = {
        "type": chart, "grid": {"categoryLines": False},
        "categoryAxes": [{"id": "CategoryAxis-1", "type": "category", "position": "bottom", "show": True, "style": {},
                          "scale": {"type": "linear"}, "labels": {"show": True, "filter": True, "truncate": 100}, "title": {}}],
        "valueAxes": [{"id": "ValueAxis-1", "name": "LeftAxis-1", "type": "value", "position": "left", "show": True, "style": {},
                       "scale": {"type": "linear", "mode": "normal"},
                       "labels": {"show": True, "rotate": 0, "filter": False, "truncate": 100}, "title": {"text": y_title}}],
        "seriesParams": series, "addTooltip": True, "addLegend": True, "legendPosition": "right",
        "times": [], "addTimeMarker": False, "labels": {"show": False},
        "thresholdLine": {"show": False, "value": 10, "width": 1, "style": "full", "color": "#E7664C"},
    }
    aggs = list(metric_aggs) + [date_agg] + ([split] if split else [])
    return _vis(vid, title, chart, params, aggs, index, query)


def pie(vid, title, index, query, agg, field, size=10):
    params = {"type": "pie", "addTooltip": True, "addLegend": True, "legendPosition": "right", "isDonut": True,
              "labels": {"show": False, "values": True, "last_level": True, "truncate": 100}}
    return _vis(vid, title, "pie", params, [agg, b_terms(field, "segment", size, aid="2")], index, query)


def table(vid, title, index, query, metric_aggs, bucket_aggs, per_page=10):
    params = {"perPage": per_page, "showPartialRows": False, "showMetricsAtAllLevels": False,
              "sort": {"columnIndex": None, "direction": None}, "showTotal": False, "totalFunc": "sum", "percentageCol": ""}
    return _vis(vid, title, "table", params, list(metric_aggs) + list(bucket_aggs), None if index is None else index, query)


def markdown(vid, title, text):
    return _vis(vid, title, "markdown", {"fontSize": 12, "openLinksInNewTab": False, "markdown": text}, [], None, "")


def dashboard(did, title, description, panels, time_from, refresh_ms=0):
    """panels: list of (vis_id, w, h). Laid out left to right on a 48-column grid."""
    panels_json, refs = [], []
    x = y = row_h = 0
    for i, (vid, w, h) in enumerate(panels):
        if x + w > 48:
            x, y, row_h = 0, y + row_h, 0
        panels_json.append({"embeddableConfig": {}, "gridData": {"x": x, "y": y, "w": w, "h": h, "i": str(i + 1)},
                            "panelIndex": str(i + 1), "version": OSD_VERSION, "panelRefName": f"panel_{i}"})
        refs.append({"name": f"panel_{i}", "type": "visualization", "id": vid})
        x += w
        row_h = max(row_h, h)
    objects.append({
        "type": "dashboard", "id": did,
        "attributes": {
            "title": title, "description": description, "hits": 0, "version": 1,
            "panelsJSON": json.dumps(panels_json),
            "optionsJSON": json.dumps({"hidePanelTitles": False, "useMargins": True}),
            "timeRestore": True, "timeFrom": time_from, "timeTo": "now",
            "refreshInterval": {"pause": refresh_ms == 0, "value": refresh_ms},
            "kibanaSavedObjectMeta": {"searchSourceJSON": json.dumps({"query": {"query": "", "language": "kuery"}, "filter": []})},
        },
        "references": refs, "migrationVersion": {"dashboard": "7.9.3"},
    })


# Daily metric filters. Every daily document is one datapoint; breakdown_type:none
# selects the per-user totals (not the per-model / per-tool breakdowns).
Q = lambda m: f'metric:"{m}"'

# ------------------------------------------------------------------ 1. Executive summary
ex = [
    (metric("kd-active-users", "Active users", DAILY, Q("messages"), m_card("user_id", "Active users")), 8, 7),
    (metric("kd-credits", "Credits used", DAILY, Q("credits"), m_sum("value", "Credits")), 8, 7),
    (metric("kd-overage", "Overage credits", DAILY, Q("overage_credits"), m_sum("value", "Overage credits")), 8, 7),
    (metric("kd-messages", "Messages", DAILY, Q("messages"), m_sum("value", "Messages")), 8, 7),
    (metric("kd-conversations", "Conversations", DAILY, Q("conversations"), m_sum("value", "Conversations")), 8, 7),
    (metric("kd-new-users", "New users", DAILY, Q("messages") + " and user_new:true", m_card("user_id", "New users")), 8, 7),
    (xy("kd-dau-by-client", "Daily active users by client type", DAILY, Q("messages"),
        [m_card("user_id", "Active users")], b_date("activity_date", "d"), b_terms("client_type", "group", 5)), 24, 12),
    (xy("kd-credits-by-tier", "Daily credits by subscription tier", DAILY, Q("credits"),
        [m_sum("value", "Credits")], b_date("activity_date", "d"), b_terms("subscription_tier", "group", 6)), 24, 12),
    (pie("kd-messages-by-model", "Messages by model", DAILY, Q("model_messages"), m_sum("value", "Messages"), "breakdown"), 16, 12),
    (pie("kd-credits-by-client", "Credits by client type", DAILY, Q("credits"), m_sum("value", "Credits"), "client_type"), 16, 12),
    (markdown("kd-notes", "About this data",
              "**Source:** Kiro OpenTelemetry daily metrics (`kiro.daily.*`), one document per user, client type, metric and day.\n\n"
              "* Days are **UTC** activity days (`activity_date`).\n"
              "* Daily data arrives once a day at 00:30 UTC for the previous day.\n"
              "* Only users who used Kiro appear. Idle licences are not in this data.\n"
              "* Live activity is on the **Kiro - Live activity** dashboard."), 16, 12),
]
dashboard("kiro-executive", "Kiro - Executive summary", "Adoption, credits and model mix from the daily metrics", ex, "now-30d")

# ------------------------------------------------------------------ 2. Users and utilization
us = [
    (table("kd-users-credits", "Users by credits (with limit and active days)", DAILY, Q("credits"),
           [m_sum("value", "Credits"), m_max("usage_limit", "Credit limit", "4"), m_card("activity_date", "Active days", "5"),
            {"id": "6", "enabled": True, "type": "max", "schema": "metric", "params": {"field": "overage_cap", "customLabel": "Overage cap"}}],
           [b_terms("user_email", "bucket", 200, "User", aid="2"), b_terms("subscription_tier", "bucket", 1, "Tier", aid="3")], 15), 30, 18),
    (table("kd-users-overage", "Users with overage", DAILY, Q("overage_credits") + " and value > 0",
           [m_sum("value", "Overage credits")], [b_terms("user_email", "bucket", 100, "User", aid="2")]), 18, 18),
    (table("kd-users-messages", "Users by messages", DAILY, Q("messages"),
           [m_sum("value", "Messages"), m_card("activity_date", "Active days", "4"), m_card("client_type", "Client types", "5")],
           [b_terms("user_email", "bucket", 200, "User", aid="2")], 15), 24, 16),
    (xy("kd-dau", "Daily active users", DAILY, Q("messages"), [m_card("user_id", "Active users")],
        b_date("activity_date", "d"), None, chart="line", mode="normal"), 24, 16),
    (xy("kd-credits-top-users", "Daily credits, top 10 users", DAILY, Q("credits"),
        [m_sum("value", "Credits")], b_date("activity_date", "d"), b_terms("user_email", "group", 10)), 48, 14),
]
dashboard("kiro-users", "Kiro - Users and utilization", "Per-user credits, limits, overage and engagement", us, "now/M")

# ------------------------------------------------------------------ 3. Models, tools and MCP
mt = [
    (xy("kd-model-messages", "Daily messages by model", DAILY, Q("model_messages"),
        [m_sum("value", "Messages")], b_date("activity_date", "d"), b_terms("breakdown", "group", 8)), 24, 12),
    (xy("kd-model-credits", "Daily credits by model", DAILY, Q("model_credits"),
        [m_sum("value", "Credits")], b_date("activity_date", "d"), b_terms("breakdown", "group", 8)), 24, 12),
    (table("kd-tools", "Tool calls run by the client", DAILY, Q("tool_calls_client"),
           [m_sum("value", "Calls"), m_card("user_id", "Users", "4")], [b_terms("breakdown", "bucket", 50, "Tool", aid="2")]), 16, 16),
    (table("kd-tool-errors", "Tool errors", DAILY, Q("tool_errors_client"),
           [m_sum("value", "Errors")], [b_terms("breakdown", "bucket", 50, "Tool", aid="2")]), 16, 16),
    (pie("kd-tool-outcomes", "Tool call outcomes", DAILY, Q("tool_calls_by_outcome_client"), m_sum("value", "Calls"), "breakdown"), 16, 16),
    (table("kd-mcp", "MCP servers: calls", DAILY, Q("mcp_server_calls_client"),
           [m_sum("value", "Calls"), m_card("user_id", "Users", "4")], [b_terms("breakdown", "bucket", 50, "MCP server", aid="2")]), 16, 14),
    (table("kd-mcp-errors", "MCP servers: errors", DAILY, Q("mcp_server_errors_client"),
           [m_sum("value", "Errors")], [b_terms("breakdown", "bucket", 50, "MCP server", aid="2")]), 16, 14),
    (table("kd-skills", "Skill loads", DAILY, Q("skill_calls_client"),
           [m_sum("value", "Loads"), m_card("user_id", "Users", "4")], [b_terms("breakdown", "bucket", 50, "Skill", aid="2")]), 16, 14),
    (pie("kd-tool-kinds", "Tool calls by kind", DAILY, Q("tool_calls_by_kind_client"), m_sum("value", "Calls"), "breakdown"), 16, 14),
    (pie("kd-agent-modes", "Tool calls by agent mode", DAILY, Q("tool_calls_by_agent_mode_client"), m_sum("value", "Calls"), "breakdown"), 16, 14),
    (pie("kd-client-versions", "Users by client version", DAILY, Q("client_version_seen"), m_card("user_id", "Users"), "breakdown", 15), 16, 14),
]
dashboard("kiro-models-tools", "Kiro - Models, tools and MCP", "Model mix, tool usage and health, MCP servers and skills (daily)", mt, "now-30d")

# ------------------------------------------------------------------ 4. Live activity (real-time events)
live = [
    (metric("ke-requests", "LLM requests", CHAT, "", m_count("Requests")), 8, 7),
    (metric("ke-credits", "Credits", CHAT, "", m_sum("credits_used", "Credits")), 8, 7),
    (metric("ke-users", "Active users", CHAT, "", m_card("user_id", "Users")), 8, 7),
    (metric("ke-p95", "p95 response time (ms)", CHAT, "", m_pct("response_duration_ms", "p95 ms", [95])), 8, 7),
    (metric("ke-tool-calls", "Tool calls", TOOL, "", m_count("Tool calls")), 8, 7),
    (metric("ke-cutoff", "Answers cut off", CHAT, "answer_cut_off:true", m_count("Cut off")), 8, 7),
    (xy("ke-requests-by-model", "Requests per minute by model", CHAT, "", [m_count("Requests")],
        b_date("event_time", "m"), b_terms("model_name", "group", 6)), 24, 12),
    (xy("ke-latency", "Response time percentiles (ms)", CHAT, "", [m_pct("response_duration_ms", "Response ms", [50, 95, 99])],
        b_date("event_time", "m"), None, chart="line", mode="normal"), 24, 12),
    (xy("ke-tool-outcomes", "Tool calls per minute by outcome", TOOL, "", [m_count("Calls")],
        b_date("event_time", "m"), b_terms("tool_outcome", "group", 6)), 24, 12),
    (table("ke-failing-tools", "Failing tools", TOOL, "tool_outcome:ERROR or tool_outcome:FAULT",
           [m_count("Errors"), m_card("user_id", "Users", "4")], [b_terms("tool_name", "bucket", 20, "Tool", aid="2"),
                                                                   b_terms("error_type", "bucket", 3, "Error type", aid="3")]), 24, 12),
    (table("ke-mcp-health", "MCP servers (live)", TOOL, "tool_kind:MCP",
           [m_count("Calls"), m_avg("tool_duration_ms", "Avg ms", "4"),
            {"id": "5", "enabled": True, "type": "max", "schema": "metric", "params": {"field": "tool_duration_ms", "customLabel": "Max ms"}}],
           [b_terms("mcp_server", "bucket", 20, "MCP server", aid="2"), b_terms("tool_outcome", "bucket", 5, "Outcome", aid="3")]), 24, 12),
    (pie("ke-agent-mode", "Requests by agent mode", CHAT, "", m_count("Requests"), "agent_mode"), 12, 12),
    (pie("ke-client-type", "Requests by client", CHAT, "", m_count("Requests"), "client_type"), 12, 12),
    (table("ke-top-users", "Most active users (live)", CHAT, "",
           [m_count("Requests"), m_sum("credits_used", "Credits", "4")], [b_terms("user_email", "bucket", 20, "User", aid="2")]), 24, 12),
]
dashboard("kiro-live", "Kiro - Live activity", "Real-time events: LLM requests and tool calls", live, "now-1h", refresh_ms=30000)

# ------------------------------------------------------------------ 5. Data quality
dq = [
    (metric("dq-days", "Days with daily data", DAILY, "", m_card("activity_date", "Days")), 12, 7),
    (metric("dq-daily-docs", "Daily documents", DAILY, "", m_count("Documents")), 12, 7),
    (metric("dq-chat-events", "Chat events", CHAT, "", m_count("Events")), 12, 7),
    (metric("dq-tool-events", "Tool events", TOOL, "", m_count("Events")), 12, 7),
    (xy("dq-docs-per-day", "Daily documents per activity day", DAILY, "", [m_count("Documents")],
        b_date("activity_date", "d"), b_terms("client_type", "group", 5)), 24, 12),
    (xy("dq-tool-lag", "Tool-call reporting delay (ms)", TOOL, "", [m_avg("ingest_lag_ms", "Avg delay"),
        {"id": "4", "enabled": True, "type": "max", "schema": "metric", "params": {"field": "ingest_lag_ms", "customLabel": "Max delay"}}],
        b_date("event_time", "h"), None, chart="line", mode="normal"), 24, 12),
    (markdown("dq-notes", "How to read this",
              "* **Days with data** should equal the number of days in the time range (minus today). A missing day means the 00:30 UTC export failed: Kiro retries 3 times and never resends.\n"
              "* Real-time events are best effort, so totals from events can be lower than the daily totals. Use the daily dashboards for billing figures.\n"
              "* Tool-call events can arrive up to 45 minutes late, because the Kiro client reports them first."), 48, 8),
]
dashboard("kiro-data-quality", "Kiro - Data quality", "Completeness and freshness of the Kiro telemetry", dq, "now-30d")

if __name__ == "__main__":
    out = os.path.join(os.path.dirname(os.path.abspath(__file__)), "kiro-insights.ndjson")
    with open(out, "w") as f:
        for o in objects:
            f.write(json.dumps(o) + "\n")
    kinds = {}
    for o in objects:
        kinds[o["type"]] = kinds.get(o["type"], 0) + 1
    print(f"wrote {out}: {kinds}")
