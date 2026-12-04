#!/usr/bin/env python3
"""R17 load-balancer stand-in (scripts/lb.py).

Usage:
    python scripts/lb.py                 # listens on lb.listen (8080)
    python scripts/lb.py --port 8080

Reads config/lb.yaml (upstreams 127.0.0.1:8001/8002). The two API
instances must already be running (run.sh --port 8001, then
run.sh --port 8002 in a second shell). On a machine with Docker,
run the real nginx template instead (config/nginx.conf); this
stand-in implements the same contract and is labelled as such.

Health checks: every lb.health_check_seconds the proxy asks each
upstream /ready; an upstream that fails is skipped for
lb.fail_timeout_seconds (max_fails). /healthz answers the
balancer's own liveness.
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.adapters.load_balancer import LoadBalancer, serve


def _parse_lb_yaml(path: Path) -> dict:
    """Minimal YAML read for config/lb.yaml (no PyYAML dependency)."""
    text = path.read_text(encoding="utf-8")
    lb: dict = {"upstreams": []}
    in_upstreams = False
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line == "upstreams:":
            in_upstreams = True
            continue
        if in_upstreams and line.startswith("- "):
            host, _, port = line[2:].strip().strip('"').partition(":")
            lb["upstreams"].append((host, int(port)))
            continue
        if in_upstreams:
            in_upstreams = False
        if ":" in line and not line.startswith("-"):
            key, _, value = line.partition(":")
            lb[key.strip()] = value.strip().strip('"')
    return lb


def main() -> int:
    parser = argparse.ArgumentParser(description="R17 load-balancer stand-in")
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument("--config", default="config/lb.yaml")
    args = parser.parse_args()

    cfg = _parse_lb_yaml(Path(args.config))
    upstreams = cfg.get("upstreams") or [("127.0.0.1", 8001), ("127.0.0.1", 8002)]
    balancer = LoadBalancer(
        upstreams,
        max_fails=int(cfg.get("max_fails", 2)),
        fail_timeout=float(cfg.get("fail_timeout_seconds", 10)),
    )
    listen = args.port or int(cfg.get("listen", 8080))
    server = serve(balancer, listen)
    print(
        f"LB stand-in listening on 127.0.0.1:{listen} "
        f"-> {[u.address for u in balancer.upstreams]} "
        f"(mode: stand-in; real nginx template: config/nginx.conf)",
        flush=True,
    )
    interval = int(cfg.get("health_check_seconds", 5))
    try:
        while True:
            health = balancer.health_check_all()
            print(f"health: {health}", flush=True)
            time.sleep(interval)
    except KeyboardInterrupt:
        server.shutdown()
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
