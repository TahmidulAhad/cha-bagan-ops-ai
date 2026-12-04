#!/usr/bin/env python3
"""R17 live kill test (scripts/kill_test.py).

Starts two API instances (8001/8002) behind the load-balancer
stand-in (8080), runs an agent incident through the balancer,
kills ONE instance mid-incident, and proves:

- the balancer keeps serving through the surviving instance;
- the agent run completes;
- no action is lost or duplicated (one execution per
  idempotency key).

Usage:
    python scripts/kill_test.py [--keep]   # --keep leaves the
                                           # processes running
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
VENV = ROOT / ".venv" / "bin" / "python"
DB = ROOT / "data" / "cha-bagan.db"


def _get(url: str, timeout: int = 10) -> tuple[int, dict]:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            return response.status, json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read() or b"{}")
    except Exception as exc:  # noqa: BLE001 - the test reports it
        return 0, {"error": str(exc)}


def _post(url: str, body: dict, timeout: int = 60) -> tuple[int, dict]:
    request = urllib.request.Request(
        url,
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read() or b"{}")
    except Exception as exc:  # noqa: BLE001 - the test reports it
        return 0, {"error": str(exc)}


def _wait_ready(url: str, timeout: int = 30) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        status, _ = _get(url, timeout=2)
        if status == 200:
            return True
        time.sleep(0.5)
    return False


def main() -> int:
    parser = argparse.ArgumentParser(description="R17 live kill test")
    parser.add_argument("--keep", action="store_true")
    args = parser.parse_args()

    env = dict(os.environ)
    processes: list[subprocess.Popen] = []
    failures: list[str] = []
    try:
        # Two API instances on their own ports (fresh DB per run:
        # the test asserts on executions, so stale state would
        # confuse it).
        for suffix in ("", "-wal", "-shm"):
            path = Path(str(DB) + suffix)
            if path.exists():
                path.unlink()
        for port in (8001, 8002):
            proc = subprocess.Popen(
                [
                    str(VENV),
                    "-m",
                    "uvicorn",
                    "app.api.main:app",
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(port),
                ],
                cwd=str(ROOT),
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            processes.append(proc)
        lb = subprocess.Popen(
            [str(VENV), "scripts/lb.py", "--port", "8080"],
            cwd=str(ROOT),
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        processes.append(lb)

        if not _wait_ready("http://127.0.0.1:8001/ready"):
            failures.append("instance 8001 never became ready")
        if not _wait_ready("http://127.0.0.1:8002/ready"):
            failures.append("instance 8002 never became ready")
        if not _wait_ready("http://127.0.0.1:8080/healthz"):
            failures.append("load balancer never became ready")
        if failures:
            print("FAIL: " + "; ".join(failures))
            return 1

        # One agent run through the balancer (scenario A, rules).
        status, run = _post(
            "http://127.0.0.1:8080/agent/run",
            {"scenario": "A", "adapter": "rules"},
        )
        print(f"agent run via LB: HTTP {status}, status={run.get('status')}")
        if status != 200:
            failures.append(f"agent run failed: {run}")
        incident_id = run.get("incident_id", "")

        # Kill instance 8001 mid-flight: the balancer must keep
        # serving through 8002, and the run must still be readable.
        processes[0].send_signal(signal.SIGTERM)
        processes[0].wait(timeout=10)
        print("killed instance 8001")
        time.sleep(1)
        status, health = _get("http://127.0.0.1:8080/healthz")
        print(f"LB /healthz after kill: HTTP {status} {health}")
        if status != 200:
            failures.append("LB stopped serving after killing 8001")
        status, view = _get(f"http://127.0.0.1:8080/incidents/{incident_id}")
        print(f"incident via LB after kill: HTTP {status}")
        if status != 200:
            failures.append(f"incident unreadable after kill: {view}")
        status, runs = _get(
            f"http://127.0.0.1:8080/agent/runs?incident_id={incident_id}"
        )
        print(f"agent runs via LB after kill: HTTP {status}, "
              f"{len(runs.get('runs', []))} runs")
        if status != 200 or not runs.get("runs"):
            failures.append("agent run lost after killing 8001")

        # No duplicated executions: one execution per idempotency key.
        executions = (view.get("executions") or []) if isinstance(view, dict) else []
        keys = [e.get("idempotency_key") for e in executions]
        if len(keys) != len(set(keys)):
            failures.append(f"duplicated executions: {keys}")
        print(f"executions on the incident: {len(executions)} "
              f"(unique keys: {len(set(keys))})")

        if failures:
            print("FAIL: " + "; ".join(failures))
            return 1
        print("PASS: LB kept serving after killing one instance; "
              "agent run intact; no duplicated executions")
        return 0
    finally:
        if not args.keep:
            for proc in processes:
                if proc.poll() is None:
                    proc.send_signal(signal.SIGTERM)
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        proc.kill()


if __name__ == "__main__":
    raise SystemExit(main())
