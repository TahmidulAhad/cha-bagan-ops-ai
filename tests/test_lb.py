"""R17 load-balancer tests — the stand-in proxy.

Two tiny HTTP servers stand in for the two API instances. The
tests prove round-robin, failover to the surviving instance, and
the balancer's own /healthz. The stand-in implements the same
contract as the nginx template (config/nginx.conf); the mode is
reported honestly as "stand-in".
"""

from __future__ import annotations

import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from app.adapters.load_balancer import LoadBalancer, make_handler, serve


def _make_server(port: int, body: bytes, fail_after: int | None = None):
    """A tiny upstream that answers with its own body, and can be
    told to fail (500) after N requests."""
    state = {"n": 0}

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def _answer(self):
            state["n"] += 1
            if fail_after is not None and state["n"] > fail_after:
                payload = b"upstream error"
                self.send_response(500)
            else:
                payload = body
                self.send_response(200)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(payload)

        do_GET = _answer
        do_POST = _answer
        do_HEAD = _answer

    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, state


@pytest.fixture()
def upstreams():
    a, state_a = _make_server(0, b"instance-a")
    b, state_b = _make_server(0, b"instance-b")
    yield (a.server_address[1], b.server_address[1], state_a, state_b)
    a.shutdown()
    b.shutdown()


def test_round_robin_alternates(upstreams):
    port_a, port_b, _, _ = upstreams
    balancer = LoadBalancer([("127.0.0.1", port_a), ("127.0.0.1", port_b)])
    bodies = [balancer.proxy("GET", "/health")[2] for _ in range(4)]
    assert bodies == [b"instance-a", b"instance-b", b"instance-a", b"instance-b"]


def test_failover_to_the_surviving_instance(upstreams):
    port_a, port_b, _, _ = upstreams
    # A balancer whose first upstream is dead (port 1 refuses)
    # must serve through the surviving instance, and keep doing
    # so on the next request (the dead one stays skipped).
    dead = LoadBalancer(
        [("127.0.0.1", 1), ("127.0.0.1", port_b)],
        max_fails=1,
        fail_timeout=60,
    )
    status, _, body = dead.proxy("GET", "/health")
    assert status == 200
    assert body == b"instance-b"
    status, _, body = dead.proxy("GET", "/health")
    assert status == 200 and body == b"instance-b"


def test_all_upstreams_down_returns_502():
    balancer = LoadBalancer([("127.0.0.1", 1), ("127.0.0.1", 2)])
    status, _, body = balancer.proxy("GET", "/health")
    assert status == 502
    assert b"no healthy upstream" in body or b"all upstreams failed" in body


def test_healthz_and_proxying_via_http(upstreams):
    port_a, port_b, _, _ = upstreams
    balancer = LoadBalancer([("127.0.0.1", port_a), ("127.0.0.1", port_b)])
    server = serve(balancer, 0)
    lb_port = server.server_address[1]
    try:
        import urllib.request

        with urllib.request.urlopen(f"http://127.0.0.1:{lb_port}/healthz") as resp:
            assert resp.status == 200
            assert b"stand-in" in resp.read()
        with urllib.request.urlopen(f"http://127.0.0.1:{lb_port}/health") as resp:
            assert resp.status == 200
            assert resp.read() in (b"instance-a", b"instance-b")
    finally:
        server.shutdown()


def test_active_health_check_marks_a_dead_upstream_down(upstreams):
    port_a, port_b, _, _ = upstreams
    balancer = LoadBalancer(
        [("127.0.0.1", 1), ("127.0.0.1", port_b)],
        max_fails=1,
        fail_timeout=60,
    )
    health = balancer.health_check_all()
    assert health["127.0.0.1:1"] is False
    assert health[f"127.0.0.1:{port_b}"] is True
