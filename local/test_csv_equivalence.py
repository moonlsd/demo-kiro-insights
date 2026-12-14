#!/usr/bin/env python3
"""Checks that the CSV backfill path produces exactly the same documents as the OpenTelemetry path.

1. Simulator -> OTLP daily metrics -> collector (file output)          = set A of (doc_id, value)
2. Simulator -> Kiro-format CSV -> csv-bridge conversion -> collector  = set B
Pass when A == B: the CSV backfill overwrites OTel documents with identical values and fills gaps.

Run: OTELCOL=/path/to/otelcol-contrib python3 local/test_csv_equivalence.py
"""
import glob
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "csv-bridge"))
import handler as bridge  # noqa: E402

OTELCOL = os.environ.get("OTELCOL", "otelcol-contrib")
TOKEN = "local-metrics-token"
ENV = dict(os.environ, AWS_ACCESS_KEY_ID="AKIDLOCALTEST", AWS_SECRET_ACCESS_KEY="local", AWS_REGION="ap-southeast-1",
           KIRO_TOKEN_METRICS=TOKEN, KIRO_TOKEN_EVENTS="local-events-token", OSIS_ENDPOINT="https://unused.local",
           OSIS_PIPELINE_PATH="/unused")


def run_collector_and(send):
    out = os.path.join(ROOT, "local", "out")
    os.makedirs(out, exist_ok=True)
    for f in glob.glob(os.path.join(out, "*.jsonl")):
        os.remove(f)
    p = subprocess.Popen([OTELCOL, f"--config=file:{ROOT}/collector/collector.yaml",
                          f"--config=file:{ROOT}/local/collector-local-override.yaml"],
                         cwd=ROOT, env=ENV, stdout=subprocess.DEVNULL, stderr=open(os.path.join(out, "equiv.log"), "w"))
    try:
        for _ in range(40):
            try:
                urllib.request.urlopen("http://localhost:13133", timeout=1)
                break
            except Exception:  # noqa: BLE001
                time.sleep(0.25)
        send()
        time.sleep(2)
    finally:
        p.terminate()
        p.wait()
    docs = {}
    with open(os.path.join(out, "daily.jsonl")) as f:
        for line in f:
            for m in json.loads(line)["resourceMetrics"][0]["scopeMetrics"][0]["metrics"]:
                for dp in m.get("sum", m.get("gauge"))["dataPoints"]:
                    a = {x["key"]: list(x["value"].values())[0] for x in dp["attributes"]}
                    docs[a["doc_id"]] = (m["name"], a.get("breakdown"), round(dp["asDouble"], 6))
    return docs


def send_otel():
    subprocess.run([sys.executable, f"{ROOT}/simulator/kiro_sim.py", "daily", "--token", TOKEN, "--days", "3", "--users", "8"],
                   check=True, stdout=subprocess.DEVNULL)


def send_csv():
    with tempfile.TemporaryDirectory() as d:
        subprocess.run([sys.executable, f"{ROOT}/simulator/kiro_sim.py", "csv", "--days", "3", "--users", "8", "--out", d],
                       check=True, stdout=subprocess.DEVNULL)
        files = glob.glob(f"{d}/kiro/AWSLogs/**/*.csv", recursive=True)
        assert files, "simulator wrote no CSV files"
        headers = {"Content-Type": "application/json", "Authorization": f"Bearer {TOKEN}"}
        for path in files:
            with open(path) as f:
                for payload in bridge.csv_text_to_otlp(f.read()):
                    bridge.post("http://localhost:4318/v1/metrics", headers, payload)


a = run_collector_and(send_otel)
b = run_collector_and(send_csv)
only_a = set(a) - set(b)
only_b = set(b) - set(a)
diff = [k for k in set(a) & set(b) if a[k] != b[k]]
print(f"OTel documents: {len(a)}  CSV documents: {len(b)}  only OTel: {len(only_a)}  only CSV: {len(only_b)}  value mismatches: {len(diff)}")
for k in list(only_a)[:5]:
    print("  only OTel:", a[k])
for k in list(only_b)[:5]:
    print("  only CSV :", b[k])
for k in diff[:5]:
    print("  mismatch :", a[k], b[k])
sys.exit(0 if not (only_a or only_b or diff) else 1)
