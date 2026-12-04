"""Phase 6 core tests — R13 own telemetry: the three 14B alerts,
the dead-man's switch, the platform's own SLO, and the own-telemetry
adapter.

Every evaluator takes an explicit ``now`` — a fake clock drives
fire → clear without sleeping.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from app.adapters import OwnTelemetry
from app.adapters.sqlite_store import SqliteStore
from app.core.own_slo import (
    ALERT_PAGE_BURN,
    ALERT_SELF_HEAL,
    ALERT_WORKER_STALL,
    AlertState,
    deadman_status,
    evaluate_own_slo,
    evaluate_page_burn,
    evaluate_self_heal,
    evaluate_worker_stall,
    parse_ts,
)

T0 = datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)


def _at(hours=0, minutes=0, seconds=0):
    return T0 + timedelta(hours=hours, minutes=minutes, seconds=seconds)


# ------------------------------------------------------------ alert state

def test_alert_state_round_trips():
    state = AlertState(
        alert_id=ALERT_PAGE_BURN,
        name="Indicator crosses the page burn threshold",
        state="firing",
        fired_at=_at().isoformat(),
        condition_since=_at(minutes=-70).isoformat(),
        detail="burning",
        evidence=[{"incident_id": "INC-H-001"}],
    )
    restored = AlertState.from_dict(ALERT_PAGE_BURN, state.name, state.to_dict())
    assert restored == state
    assert restored.to_dict()["fired_at"] == state.fired_at


def test_parse_ts_handles_sqlite_and_iso():
    assert parse_ts("2026-12-04 12:00:00") == T0
    assert parse_ts("2026-12-04T12:00:00Z") == T0
    assert parse_ts("2026-12-04T12:00:00+06:00") == datetime(
        2026, 12, 4, 6, 0, tzinfo=timezone.utc
    )
    assert parse_ts("") is None
    assert parse_ts("not a time") is None


# ------------------------------------------------------------ 14B alert (1)

def test_page_burn_fires_after_the_observation_window():
    # The burn crossed the threshold at T0 (the first evaluation
    # records the condition's start).
    state = evaluate_page_burn(True, None, _at(), 3600, 3600)
    assert state.state == "ok"
    assert state.condition_since is not None
    assert "not firing yet" in state.detail
    state = evaluate_page_burn(
        True, state, _at(minutes=30), 3600, 3600
    )
    assert state.state == "ok"
    state = evaluate_page_burn(
        True, state, _at(minutes=60), 3600, 3600
    )
    assert state.state == "firing"
    assert state.fired_at is not None
    # fired_at is when the window completed: T0 + 1h.
    assert parse_ts(state.fired_at) == _at(hours=1)


def test_page_burn_clears_after_the_recovery_window():
    state = evaluate_page_burn(True, None, _at(), 3600, 3600)
    firing = evaluate_page_burn(True, state, _at(hours=1), 3600, 3600)
    assert firing.state == "firing"
    # The burn drops at T0+2h: still firing until the recovery
    # window elapses (the recovery clock starts at the first
    # evaluation that sees the condition absent).
    state = evaluate_page_burn(
        False, firing, _at(hours=2), 3600, 3600
    )
    assert state.state == "firing"
    state = evaluate_page_burn(
        False, state, _at(hours=2, minutes=30), 3600, 3600
    )
    assert state.state == "firing"
    assert "still firing" in state.detail
    state = evaluate_page_burn(
        False, state, _at(hours=3), 3600, 3600
    )
    assert state.state == "ok"
    assert state.cleared_at is not None
    assert parse_ts(state.cleared_at) == _at(hours=3)


def test_page_burn_condition_since_comes_from_the_evidence():
    # The burn started 2h before the first evaluation — the
    # observation window is measured from the evidence, not from
    # when the evaluator first ran.
    state = evaluate_page_burn(
        True,
        None,
        _at(),
        3600,
        3600,
        condition_since=_at(hours=-2),
    )
    assert state.state == "firing"
    assert parse_ts(state.fired_at) == _at(hours=-1)


# ------------------------------------------------------------ 14B alert (2)

def test_worker_stall_unarmed_before_the_first_heartbeat():
    state = evaluate_worker_stall(
        None, None, 300, 600, armed=False, prior=None,
        now=_at(), observation_window_s=300, recovery_window_s=300,
    )
    assert state.state == "no_data"
    assert "not armed" in state.detail


def test_worker_stall_fires_when_the_heartbeat_goes_stale():
    # Last beat at T0; the stall threshold is 300s and the
    # observation window is 300s, so the alert fires 5 minutes
    # after the last beat.
    state = evaluate_worker_stall(
        240.0, None, 300, 600, armed=True, prior=None,
        now=_at(minutes=4), observation_window_s=300,
        recovery_window_s=300, condition_since=_at(),
    )
    assert state.state == "ok"  # 240s old: stalled? no — under 300s
    state = evaluate_worker_stall(
        360.0, None, 300, 600, armed=True, prior=state,
        now=_at(minutes=6), observation_window_s=300,
        recovery_window_s=300, condition_since=_at(),
    )
    assert state.state == "firing"
    assert state.fired_at is not None


def test_worker_stall_fires_on_queue_age_alone():
    state = evaluate_worker_stall(
        10.0, 700.0, 300, 600, armed=True, prior=None,
        now=_at(minutes=12), observation_window_s=300,
        recovery_window_s=300, condition_since=_at(minutes=2),
    )
    assert state.state == "firing"
    assert "queued item" in state.detail


def test_worker_stall_clears_when_the_beat_resumes():
    firing = evaluate_worker_stall(
        360.0, None, 300, 600, armed=True, prior=None,
        now=_at(minutes=6), observation_window_s=300,
        recovery_window_s=300, condition_since=_at(),
    )
    assert firing.state == "firing"
    # A fresh beat at T0+6m: the condition is false, but the
    # alert stays firing until the 5-minute recovery window.
    state = evaluate_worker_stall(
        5.0, None, 300, 600, armed=True, prior=firing,
        now=_at(minutes=6), observation_window_s=300,
        recovery_window_s=300,
    )
    assert state.state == "firing"
    state = evaluate_worker_stall(
        300.0, None, 300, 600, armed=True, prior=state,
        now=_at(minutes=11), observation_window_s=300,
        recovery_window_s=300,
    )
    assert state.state == "ok"
    assert state.cleared_at is not None


# ------------------------------------------------------------ 14B alert (3)

def test_self_heal_fires_on_observation_not_on_a_hold():
    # A revert is an event, not a state: one revert inside the
    # observation window fires the alert when observed — a hold
    # requirement would make it unfireable.
    state = evaluate_self_heal(
        [_at(minutes=-10)], None, _at(), 3600, 3600
    )
    assert state.state == "firing"
    assert parse_ts(state.fired_at) == _at(minutes=-10)
    assert parse_ts(state.condition_since) == _at(minutes=-10)


def test_self_heal_ignores_a_revert_outside_the_window():
    state = evaluate_self_heal(
        [_at(hours=-2)], None, _at(), 3600, 3600
    )
    assert state.state == "ok"
    assert state.fired_at is None


def test_self_heal_clears_after_the_recovery_window():
    firing = evaluate_self_heal(
        [_at(minutes=-10)], None, _at(), 3600, 3600
    )
    assert firing.state == "firing"
    # The revert aged out at T0+50m (10m before T0 + 1h window);
    # the alert clears one recovery window after that.
    state = evaluate_self_heal(
        [_at(minutes=-10)], firing, _at(hours=1), 3600, 3600
    )
    assert state.state == "firing"  # absent 10m of the 1h recovery
    state = evaluate_self_heal(
        [_at(minutes=-10)], state, _at(hours=2), 3600, 3600
    )
    assert state.state == "ok"
    assert state.cleared_at is not None
    # cleared when the recovery window completed: 50m + 1h.
    assert parse_ts(state.cleared_at) == _at(hours=1, minutes=50)


def test_self_heal_stays_firing_while_reverts_continue():
    firing = evaluate_self_heal(
        [_at(minutes=-10)], None, _at(), 3600, 3600
    )
    state = evaluate_self_heal(
        [_at(minutes=-10), _at(minutes=-5)], firing, _at(), 3600, 3600
    )
    assert state.state == "firing"
    # fired_at stays the first revert's time.
    assert parse_ts(state.fired_at) == _at(minutes=-10)


# ------------------------------------------------------------ dead-man's switch

def test_deadman_unarmed_with_no_heartbeat():
    status = deadman_status(None, _at(), 180)
    assert status["state"] == "no_data"
    assert status["gap_seconds"] is None


def test_deadman_ok_when_the_beat_is_fresh():
    status = deadman_status(_at(minutes=-1), _at(), 180)
    assert status["state"] == "ok"
    assert status["gap_seconds"] == 60.0


def test_deadman_fires_when_the_heartbeat_stops():
    status = deadman_status(_at(minutes=-5), _at(), 180)
    assert status["state"] == "firing"
    assert status["gap_seconds"] == 300.0
    assert "stopped reporting" in status["detail"]


# ------------------------------------------------------------ own SLO

def test_own_slo_no_data_without_enough_decisions():
    result = evaluate_own_slo(
        [1.2, 0.8], [_at(minutes=-2), _at(minutes=-1)],
        _at(), 300.0, 0.999, min_samples=3,
    )
    assert result["status"] == "no_data"
    assert result["decision_latency"]["status"] == "no_data"
    assert result["decision_latency"]["p95_seconds"] == 1.2


def test_own_slo_met_and_breaching():
    beats = [_at(minutes=-m) for m in range(10, 0, -1)]
    met = evaluate_own_slo(
        [1.0, 2.0, 3.0], beats, _at(), 300.0, 0.999, min_samples=3
    )
    assert met["decision_latency"]["status"] == "met"
    assert met["decision_latency"]["p95_seconds"] == 3.0
    assert met["availability"]["status"] == "met"
    assert met["status"] == "met"
    breaching = evaluate_own_slo(
        [1.0, 2.0, 400.0], beats, _at(), 300.0, 0.999, min_samples=3
    )
    assert breaching["decision_latency"]["status"] == "breaching"
    assert breaching["status"] == "breaching"


def test_own_slo_no_data_without_heartbeats():
    result = evaluate_own_slo(
        [1.0, 2.0, 3.0], [], _at(), 300.0, 0.999, min_samples=3
    )
    assert result["availability"]["status"] == "no_data"
    assert result["status"] == "no_data"


# ------------------------------------------------------------ adapter

def test_own_telemetry_adapter_round_trip(tmp_path):
    store = SqliteStore(tmp_path / "own.db")
    own = OwnTelemetry(store)
    own.heartbeat(source="worker")
    span = own.record_span(
        "own-INC-A-001", "stage:observe", "observe",
        kind="stage", attributes={"scenario_id": "A"},
        started_at=_at().isoformat(), ended_at=_at(seconds=2).isoformat(),
        duration_ms=2000.0,
    )
    assert span["trace_id"] == "own-INC-A-001"
    assert span["duration_ms"] == 2000.0
    own.metric("decisions_total", 1.0, {"scenario": "A"})
    own.log("INFO", "incident detected", trace_id="own-INC-A-001")
    assert own.last_heartbeat("worker") is not None
    assert len(own.spans(trace_id="own-INC-A-001")) == 1
    assert own.metrics(name="decisions_total")[0]["value"] == 1.0
    assert own.logs()[0]["message"] == "incident detected"


def test_stage_clock_marks_one_span_per_stage(tmp_path):
    from app.adapters.own_telemetry import StageClock

    store = SqliteStore(tmp_path / "own2.db")
    own = OwnTelemetry(store)
    clock = StageClock(own, "own-INC-A-001")
    clock.mark("observe", {"scenario_id": "A"})
    clock.mark("attribute", {"mechanism": "pool_overflow"})
    spans = own.spans(trace_id="own-INC-A-001")
    assert [s["name"] for s in spans] == [
        "stage:observe",
        "stage:attribute",
    ]
    assert all(s["duration_ms"] >= 0 for s in spans)
    assert spans[0]["attributes"]["scenario_id"] == "A"


def test_tool_call_and_reasoning_spans_name_the_adapter(tmp_path):
    store = SqliteStore(tmp_path / "own3.db")
    own = OwnTelemetry(store)
    tool = own.tool_call(
        "own-evidence-I", "query_metrics", {"query": "sum(up)"},
        result="query: 1 series",
    )
    assert tool["name"] == "tool:query_metrics"
    assert tool["attributes"]["tool"] == "query_metrics"
    reasoning = own.reasoning(
        "own-INC-I-001", adapter="rules", input_digest="I:ATTRIBUTED"
    )
    assert reasoning["name"] == "reasoning"
    assert reasoning["attributes"]["adapter"] == "rules"
