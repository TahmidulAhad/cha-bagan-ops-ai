"""Load-balancer stand-in for R17.

The statement requires at least two API instances behind a free
local load balancer, and the organiser ships an nginx template
(config/nginx.conf — a copy of pset_final/stack/lb/nginx.conf).
This VM has no nginx, haproxy, docker, traefik or envoy, so this
module is a small standard-library reverse proxy that implements
the same contract as that template:

- round-robin across the upstreams in config.yaml (lb.upstreams);
- passive health checks: an upstream that fails is skipped for
  lb.fail_timeout seconds (nginx max_fails / fail_timeout);
- retry on the next healthy upstream on error/timeout/502/503
  (proxy_next_upstream);
- a ``/healthz`` endpoint on the balancer itself;
- every request gets an X-Request-Id (the same idempotency /
  tracing key the API uses).

It is honestly labelled a STAND-IN wherever it is surfaced
(config lb.mode "stand-in", /healthz body, README, ADR): on a
machine with Docker, the real nginx template runs unchanged
against the same two instance ports.
"""

from __future__ import annotations

import http.client
import json
import threading
import time
import uuid
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


@dataclass
class Upstream:
    host: str
    port: int
    fails: int = 0
    # Unix time after which this upstream may be tried again.
    next_retry_at: float = 0.0

    @property
    def healthy(self) -> bool:
        return time.monotonic() >= self.next_retry_at

    @property
    def address(self) -> str:
        return f"{self.host}:{self.port}"


class LoadBalancer:
    """Round-robin proxy with passive health checks (nginx contract)."""

    def __init__(
        self,
        upstreams: list[tuple[str, int]],
        max_fails: int = 2,
        fail_timeout: float = 10.0,
        connect_timeout: float = 2.0,
        read_timeout: float = 30.0,
    ):
        self.upstreams = [Upstream(h, p) for h, p in upstreams]
        self.max_fails = max_fails
        self.fail_timeout = fail_timeout
        self.connect_timeout = connect_timeout
        self.read_timeout = read_timeout
        self._lock = threading.Lock()
        self._next = 0

    # ------------------------------------------------------------ routing

    def pick(self) -> Upstream | None:
        """Next healthy upstream in round-robin order, or None."""
        with self._lock:
            for _ in range(len(self.upstreams)):
                upstream = self.upstreams[self._next % len(self.upstreams)]
                self._next += 1
                if upstream.healthy:
                    return upstream
        return None

    def _record_failure(self, upstream: Upstream) -> None:
        with self._lock:
            upstream.fails += 1
            if upstream.fails >= self.max_fails:
                upstream.next_retry_at = time.monotonic() + self.fail_timeout
                upstream.fails = 0

    def _record_success(self, upstream: Upstream) -> None:
        with self._lock:
            upstream.fails = 0

    # ------------------------------------------------------------ proxying

    def proxy(
        self,
        method: str,
        path: str,
        body: bytes = b"",
        headers: dict[str, str] | None = None,
    ) -> tuple[int, list[tuple[str, str]], bytes]:
        """Send the request to a healthy upstream, retrying the
        next one on error/timeout/502/503. Returns
        (status, headers, body). (502, [], b'') means every
        upstream is down."""
        headers = dict(headers or {})
        headers.setdefault("X-Request-Id", str(uuid.uuid4()))
        attempts = len(self.upstreams)
        for _ in range(attempts):
            upstream = self.pick()
            if upstream is None:
                return 502, [], b"no healthy upstream"
            try:
                # The socket timeout here is the READ timeout: an
                # agent run takes seconds, so the 2s connect
                # timeout would kill every slow response. The
                # health checker keeps its own 2s timeout for
                # /ready.
                connection = http.client.HTTPConnection(
                    upstream.host,
                    upstream.port,
                    timeout=self.read_timeout,
                )
                connection.request(method, path, body=body, headers=headers)
                response = connection.getresponse()
                data = response.read()
                status = response.status
                response_headers = [
                    (k, v) for k, v in response.getheaders()
                ]
                connection.close()
            except Exception:
                self._record_failure(upstream)
                continue
            if status in (502, 503):
                self._record_failure(upstream)
                continue
            self._record_success(upstream)
            return status, response_headers, data
        return 502, [], b"all upstreams failed"

    # ------------------------------------------------------- health checks

    def check_upstream(self, upstream: Upstream) -> bool:
        """One active health check against /ready (R17: readiness
        must reflect dependency state). A healthy answer clears the
        failure count; a failure marks it down for fail_timeout."""
        try:
            connection = http.client.HTTPConnection(
                upstream.host, upstream.port, timeout=self.connect_timeout
            )
            connection.request("GET", "/ready")
            response = connection.getresponse()
            response.read()
            connection.close()
            if response.status == 200:
                self._record_success(upstream)
                return True
        except Exception:
            pass
        self._record_failure(upstream)
        return False

    def health_check_all(self) -> dict[str, bool]:
        return {
            upstream.address: self.check_upstream(upstream)
            for upstream in self.upstreams
        }


_HOP_BY_HOP = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
}


def make_handler(balancer: LoadBalancer):
    """Build a ThreadingHTTPServer handler that proxies everything
    except /healthz (the balancer's own liveness answer)."""

    class ProxyHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):  # keep the proxy quiet
            pass

        def _handle(self) -> None:
            if self.path == "/healthz":
                body = json.dumps(
                    {
                        "status": "ok",
                        "mode": "stand-in",
                        "upstreams": [u.address for u in balancer.upstreams],
                        "healthy": balancer.health_check_all(),
                    }
                ).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length) if length else b""
            headers = {
                k: v
                for k, v in self.headers.items()
                if k.lower() not in _HOP_BY_HOP
                and k.lower() != "host"
            }
            status, response_headers, data = balancer.proxy(
                self.command, self.path, body=body, headers=headers
            )
            self.send_response(status)
            sent_length = False
            for key, value in response_headers:
                if key.lower() in _HOP_BY_HOP:
                    continue
                if key.lower() == "content-length":
                    sent_length = True
                self.send_header(key, value)
            if not sent_length:
                self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(data)

        do_GET = _handle
        do_POST = _handle
        do_PUT = _handle
        do_PATCH = _handle
        do_DELETE = _handle
        do_HEAD = _handle

    return ProxyHandler


def serve(balancer: LoadBalancer, listen_port: int) -> ThreadingHTTPServer:
    """Start the proxy in a background thread; health checks run
    on the same thread that calls health_check_all()."""
    server = ThreadingHTTPServer(
        ("127.0.0.1", listen_port), make_handler(balancer)
    )
    thread = threading.Thread(
        target=server.serve_forever, daemon=True, name="lb-proxy"
    )
    thread.start()
    return server
