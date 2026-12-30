"""Operator-only local status. Print aggregates, never raw Compose data or logs."""

import json
import math
import subprocess
from collections import Counter

SERVICES = ("api", "db", "worker", "redis", "storage", "keycloak")


def compose(*args):
    return subprocess.check_output(
        ["docker", "compose", *args], stderr=subprocess.DEVNULL, text=True
    )


def requests(log):
    codes = Counter()
    timings = []
    size = waiting = errors = 0
    for line in log.splitlines():
        _, sep, data = line.partition("geo_request ")
        if not sep:
            continue
        try:
            record = json.loads(data)
            code = int(record["status"])
            elapsed = float(record["ms"])
            current, queue, rejected = (
                int(record[key]) for key in ("pool_size", "pool_waiting", "pool_errors")
            )
        except (ValueError, KeyError, TypeError):
            continue
        codes[code] += 1
        timings.append(elapsed)
        size, waiting, errors = (
            max(size, current),
            max(waiting, queue),
            max(errors, rejected),
        )
    return {
        "requests": len(timings),
        "status": dict(codes),
        "server_5xx": sum(n for code, n in codes.items() if 500 <= code < 600),
        "http_429": codes[429],
        "p95_headers_ms": sorted(timings)[math.ceil(0.95 * len(timings)) - 1]
        if timings
        else None,
        "peak_pool_size": size,
        "peak_waiters": waiting,
        "pool_errors_since_start": errors,
    }


def main():
    states = {}
    for line in compose("ps", "--all", "--format", "json", *SERVICES).splitlines():
        row = json.loads(line)
        states[row["Service"]] = row.get("Health") or row["State"]
    report = {"services": {name: states.get(name, "missing") for name in SERVICES}}
    healthy = all(
        report["services"][name] == ("running" if name == "worker" else "healthy")
        for name in SERVICES
    )
    if states.get("api"):
        report["recent"] = requests(
            compose("logs", "--no-log-prefix", "--tail=2000", "api")
        )
    if states.get("db") == "healthy":
        report["jobs"] = json.loads(
            compose(
                "exec",
                "-T",
                "db",
                "psql",
                "-XAt",
                "-U",
                "postgres",
                "-d",
                "geo",
                "-c",
                """SELECT json_build_object(
                'failed', count(*) FILTER (WHERE status='FAILED'),
                'pending', count(*) FILTER (WHERE status IN ('QUEUED','RETRYING','RUNNING')),
                'overdue', (SELECT count(*) FROM pending_ingestions WHERE available_at < now()-interval '1 minute'))
                FROM ingestion_jobs""",
            )
        )
        healthy &= report["jobs"]["overdue"] == 0
    if healthy:
        report["worker_ping"] = (
            compose(
                "exec",
                "-T",
                "worker",
                "python",
                "-c",
                "from app.worker import queue; print(bool(queue.control.ping(timeout=2)))",
            ).strip()
            == "True"
        )
        healthy &= report["worker_ping"]
    print(json.dumps(report, indent=2))
    if not healthy:
        raise SystemExit(1)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError, subprocess.CalledProcessError):
        raise SystemExit("Could not complete the Compose status checks.") from None
