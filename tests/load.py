"""Bounded, read-only benchmark of the published GEO-006/007 scopes on loopback."""

import json
import math
import re
import subprocess
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection, HTTPException
from statistics import median
from time import perf_counter, sleep

from playwright.sync_api import sync_playwright

from tests.browser import compose, sign_in

REQUESTS = 96
SCOPES = (
    (0, "development", "main"),
    (1, "development", "main"),
    (0, "development", "review"),
    (1, "secondary", "main"),
)
ROUTES = (
    (
        "/analytics/rainfall",
        {
            "indicator": "RAIN_TOTAL",
            "first": {"station": "DUWS", "period": "2024-04"},
            "second": {"station": "ADWS", "period": "2024-04"},
        },
    ),
    ("/gis/stations", {"source_id": "noaa-ghcnh-stations"}),
)
# One connection throughout. Include any background geo_app activity in the peak.
OBSERVER = """
import psycopg, sys
with psycopg.connect("", autocommit=True) as conn:
    for _ in sys.stdin:
        print(*conn.execute('''SELECT
            (SELECT sessions FROM pg_stat_database WHERE datname=current_database()),
            count(*), count(*) FILTER (WHERE state='active')
            FROM pg_stat_activity WHERE datname=current_database()
            AND usename=current_user AND pid<>pg_backend_pid()''').fetchone())
"""


def request(http, tokens, i):
    who = (i // 2) % len(SCOPES)
    user, tenant, workspace = SCOPES[who]
    route, body = ROUTES[i % 2]
    headers = {
        "Content-Type": "application/json",
        "Authorization": "Bearer " + tokens[user],
        "X-Tenant-ID": tenant,
        "X-Workspace-ID": workspace,
    }
    try:
        http.request("POST", route, json.dumps(body), headers)
        response = http.getresponse()
        raw = response.read()
        if response.status != 200:
            return str(response.status)
        result = json.loads(raw)
        if response.getheader("Cache-Control") != "no-store":
            return "cache"
        if result["status"] != ("INSUFFICIENT_DATA" if who else "OK"):
            return "scope"
        if i % 2:
            if len(result["collection"]["features"]) != (0 if who else 5) or bool(
                result["import"]
            ) != (who == 0):
                return "station_scope"
        elif who:
            if {"first", "second", "difference"} & result.keys():
                return "rainfall_scope"
        elif result["difference"] != "54.38":
            return "comparison"
        return "ok"
    except (HTTPException, OSError, ValueError, TypeError, KeyError):
        http.close()
        return "transport_or_schema"


def measure(port, tokens, concurrency, monitor):
    def sample():
        monitor.stdin.write("sample\n")
        monitor.stdin.flush()
        return tuple(map(int, monitor.stdout.readline().split()))

    def run(start):
        http = HTTPConnection("127.0.0.1", port, timeout=10)
        results = []
        try:
            for i in range(start, REQUESTS, concurrency):
                before = perf_counter()
                outcome = request(http, tokens, i)
                results.append(((perf_counter() - before) * 1000, outcome))
            return results
        finally:
            http.close()

    sleep(1.2)  # Allow PostgreSQL to flush previous session statistics.
    baseline, _, _ = sample()
    samples = []
    with ThreadPoolExecutor(max_workers=concurrency) as clients:
        start = perf_counter()
        futures = [clients.submit(run, i) for i in range(concurrency)]
        while not all(f.done() for f in futures):
            samples.append(sample())
            sleep(0.02)
        elapsed = perf_counter() - start
        results = [r for f in futures for r in f.result()]
    sleep(1.2)
    sessions, _, _ = sample()
    times = sorted(r[0] for r in results)
    outcomes = Counter(r[1] for r in results)
    print(
        json.dumps(
            {
                "clients": concurrency,
                "requests": len(times),
                "outcomes": outcomes,
                "errors": len(times) - outcomes["ok"],
                "p50_ms": round(median(times), 2),
                "p95_ms": round(times[math.ceil(len(times) * 0.95) - 1], 2),
                "requests_per_second": round(len(times) / elapsed, 2),
                "sessions_delta": sessions - baseline,
                "peak_connections": max(s[1] for s in samples),
                "peak_active": max(s[2] for s in samples),
                "samples": len(samples),
            }
        ),
        flush=True,
    )
    return outcomes["ok"] == REQUESTS


def main():
    api, issuer = compose("port", "api", "8000"), compose("port", "keycloak", "8080")
    if not all(
        re.fullmatch(r"127\.0\.0\.1:\d+", endpoint) for endpoint in (api, issuer)
    ):
        raise SystemExit("Only local Compose ports are supported")
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chrome", headless=True)
        tokens = [
            sign_in(browser.new_page(), "http://" + api, "http://" + issuer, name)
            for name in ("analyst-a", "analyst-b")
        ]
        browser.close()
    with subprocess.Popen(
        ["docker", "compose", "exec", "-T", "api", "python", "-u", "-c", OBSERVER],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    ) as monitor:
        for clients in (1, 4, 8):
            if not measure(int(api.split(":")[1]), tokens, clients, monitor):
                raise SystemExit("Read-only verification failed")


if __name__ == "__main__":
    main()
