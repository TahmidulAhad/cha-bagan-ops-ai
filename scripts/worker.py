#!/usr/bin/env python3
"""R17 worker process (scripts/worker.py) — the SEPARATE process
for background work.

The API instances serve requests; this process does the work that
must keep happening whether or not anyone is watching:

- a heartbeat every 60 s (the dead-man's switch in R13 watches
  it: silence is itself an alert);
- the outbox drain: telemetry that arrived while the Collector
  was degraded is replayed through the pipeline once the
  Collector recovers. The backends dedupe on their natural keys,
  so a drain after a partial recovery cannot double-count.

It shares the SAME database file as the API instances (WAL mode
+ busy_timeout in the store, R17), so a heartbeat or a drained
item is visible to every instance at once.

Usage:
    python scripts/worker.py                 # every 60 s, forever
    python scripts/worker.py --once          # one pass (tests)
    python scripts/worker.py --interval 10   # every 10 s
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.adapters import CollectorPipeline, OwnTelemetry, SqliteStore, load_config


def one_pass(config, store, collector, own) -> dict:
    """One worker pass: heartbeat + outbox drain. Returns what
    happened, so a test can assert on it."""
    own.heartbeat(source="worker")
    degraded, reason = collector.is_degraded()
    drained: list[dict] = []
    if degraded:
        return {
            "heartbeat": True,
            "degraded": True,
            "reason": reason,
            "drained": 0,
        }
    items = store.outbox_drain()
    for item in items:
        payload = item.get("payload") or {}
        result = collector.ingest(payload)
        drained.append(
            {
                "scenario_id": item.get("scenario_id"),
                "kind": item.get("kind"),
                "status": result.get("status"),
            }
        )
    return {
        "heartbeat": True,
        "degraded": False,
        "drained": len(drained),
        "items": drained,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="R17 worker process")
    parser.add_argument("--interval", type=int, default=60)
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--config", default="config.yaml")
    parser.add_argument("--db", default="data/cha-bagan.db")
    args = parser.parse_args()

    config = load_config(args.config)
    store = SqliteStore(args.db)
    project_root = Path(args.config).resolve().parent
    collector = CollectorPipeline(
        config.telemetry, store, project_root=project_root
    )
    own = OwnTelemetry(store)
    print(
        "worker started: heartbeat every "
        f"{args.interval}s, outbox drain on recovery "
        f"(db {args.db})",
        flush=True,
    )
    try:
        while True:
            result = one_pass(config, store, collector, own)
            print(f"worker pass: {result}", flush=True)
            if args.once:
                return 0
            time.sleep(args.interval)
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
