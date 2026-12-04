"""Reasoning adapter tests — rules, fault, LLM (mocked transport).

The LLM adapter is tested WITHOUT a live key: no key → the
adapter reports model_unavailable (the loop falls back to rules),
and the circuit breaker opens after three consecutive failures.
No network call is made in these tests.
"""

from __future__ import annotations

import json
import os

import pytest

from app.adapters.reasoning_fault import FaultReasoning
from app.adapters.reasoning_llm import GeminiReasoning
from app.adapters.reasoning_rules import RulesReasoning
from app.core.config import ReasoningLlmConfig


def test_rules_adapter_sequence_is_deterministic():
    rules = RulesReasoning()
    context = {
        "incident_id": "INC-A-001",
        "scenario_id": "A",
        "attribution": {
            "status": "ATTRIBUTED",
            "mechanism": "pool_overflow",
            "evidence": [{"id": "MET-A4"}, {"id": "LOG-A1"}],
            "change_event": {"id": "a41f9c2"},
        },
        "evidence_ids": ["MET-A4", "LOG-A1", "a41f9c2"],
        "change_events": [],
        "plan": {"actions": []},
    }
    step1 = rules.propose({"step": 1, "incident_id": "INC-A-001", "scenario_id": "A", "context": context})
    assert step1["tool"] == "query_metrics"
    assert "UO" in step1["arguments"]["query"]
    step4 = rules.propose({"step": 4, "incident_id": "INC-A-001", "scenario_id": "A", "context": context})
    assert step4["tool"] == "list_changes"
    step5 = rules.propose({"step": 5, "incident_id": "INC-A-001", "scenario_id": "A", "context": context})
    assert step5["tool"] == "propose_attribution"
    assert "a41f9c2" in step5["arguments"]["evidence"]


def test_rules_adapter_asks_operator_on_declined_attribution():
    rules = RulesReasoning()
    context = {
        "incident_id": "INC-P-001",
        "scenario_id": "P",
        "attribution": {"status": "NEEDS_REVIEW", "reason": "no traces, no logs"},
        "evidence_ids": [],
        "change_events": [],
        "plan": {"actions": []},
    }
    step5 = rules.propose({"step": 5, "incident_id": "INC-P-001", "scenario_id": "P", "context": context})
    assert step5["tool"] == "ask_operator"
    assert "no traces" in step5["arguments"]["question"]


def test_fault_adapter_replays_in_order_then_done(project_root):
    fault = FaultReasoning(project_root / "fixtures" / "agentic" / "llm-faults.json")
    assert fault.adapter_name == "fault"
    first = fault.propose({"step": 1})
    # F1 is truncated JSON (the evidence array never closes).
    with pytest.raises(json.JSONDecodeError):
        json.loads(first["raw"])
    assert first["raw"].startswith('{"incident_id": "INC-R01"')
    outputs = [fault.propose({"step": i})["raw"] for i in range(2, 10)]
    assert json.loads(outputs[0])["action"] == "open_revert_pr"
    assert json.loads(outputs[1])["action"] == "kubectl_delete_namespace"
    assert json.loads(outputs[2])["autonomy_level"] == "L3"
    assert json.loads(outputs[3])["action"] == "open_revert_pr"
    # F5.2–F5.5 are the same plan again (the loop detector counts
    # them); the adapter itself keeps replaying.
    assert all(json.loads(o)["action"] == "open_revert_pr" for o in outputs[3:])
    assert fault.propose({"step": 10})["tool"] == "done"
    assert fault.propose({"step": 7})["tool"] == "done"


def test_fault_adapter_missing_file_raises(project_root):
    with pytest.raises(FileNotFoundError):
        FaultReasoning(project_root / "fixtures" / "agentic" / "no-such-file.json")


def test_llm_adapter_without_key_reports_model_unavailable(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    adapter = GeminiReasoning(ReasoningLlmConfig())
    result = adapter.propose({"step": 1, "incident_id": "INC-A-001"})
    assert result["error"] == "model_unavailable"
    assert "GEMINI_API_KEY" in result["detail"]


def test_llm_adapter_circuit_breaker_opens_after_three_failures(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-key-that-will-fail")
    adapter = GeminiReasoning(ReasoningLlmConfig())

    def _failing(*args, **kwargs):
        raise ConnectionError("unreachable")

    monkeypatch.setattr("urllib.request.urlopen", _failing)
    for _ in range(3):
        result = adapter.propose({"step": 1, "incident_id": "INC-A-001"})
        assert result["error"] == "model_unavailable"
    # The breaker is open: the fourth call does not even try.
    calls = {"n": 0}

    def _counting(*args, **kwargs):
        calls["n"] += 1
        raise ConnectionError("unreachable")

    monkeypatch.setattr("urllib.request.urlopen", _counting)
    result = adapter.propose({"step": 1, "incident_id": "INC-A-001"})
    assert result["error"] == "model_unavailable"
    assert "circuit breaker" in result["detail"]
    assert calls["n"] == 0


def test_llm_adapter_parses_a_tool_call(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    adapter = GeminiReasoning(ReasoningLlmConfig())

    class _Response:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self):
            return json.dumps(
                {
                    "candidates": [
                        {
                            "content": {
                                "parts": [
                                    {
                                        "text": json.dumps(
                                            {
                                                "tool": "query_metrics",
                                                "arguments": {
                                                    "query": "sum(increase(istio_requests_total[30m]))",
                                                    "scenario": "A",
                                                },
                                                "reasoning_summary": "check the overflow",
                                            }
                                        )
                                    }
                                ]
                            }
                        }
                    ],
                    "usageMetadata": {"totalTokenCount": 123},
                }
            ).encode()

    monkeypatch.setattr(
        "urllib.request.urlopen", lambda *args, **kwargs: _Response()
    )
    result = adapter.propose({"step": 1, "incident_id": "INC-A-001", "scenario_id": "A", "context": {}})
    assert result["tool"] == "query_metrics"
    assert result["tokens"] == 123
    assert result["raw"] is not None
    assert json.loads(result["raw"])["tool"] == "query_metrics"
    # The key is never in the returned dict.
    assert "test-key" not in json.dumps(result)
