"""Section 19 ports test — all ten ports exist in app/core/ports.py.

The hexagonal architecture requires the domain core to define its
ports (driven and driving) and the adapters to implement them.
This test asserts the full port list from Section 19 is present,
so a missing port fails the build instead of failing at demo time.
"""

from __future__ import annotations

from app.core import ports

EXPECTED_PORTS = (
    "MetricsQuery",
    "LogQuery",
    "TraceQuery",
    "ChangeEvent",
    "Remediation",
    "Reasoning",
    "Notification",
    "AuditStore",
    "Clock",
    "IncidentCommand",
)


def test_all_ten_section_19_ports_are_defined():
    for name in EXPECTED_PORTS:
        assert hasattr(ports, name), f"missing port: {name}"


def test_ports_are_protocols():
    import typing

    for name in EXPECTED_PORTS:
        cls = getattr(ports, name)
        assert isinstance(cls, type)
        assert issubclass(cls, typing.Protocol), f"{name} is not a Protocol"


def test_reasoning_port_has_propose():
    assert "propose" in ports.Reasoning.__dict__ or hasattr(
        ports.Reasoning, "propose"
    )


def test_remediation_port_has_the_write_methods():
    methods = {m for m in dir(ports.Remediation) if not m.startswith("_")}
    assert {"open_revert_pr", "apply_simulated_action"} <= methods


def test_audit_store_port_records_events():
    methods = {m for m in dir(ports.AuditStore) if not m.startswith("_")}
    assert "record_event" in methods
