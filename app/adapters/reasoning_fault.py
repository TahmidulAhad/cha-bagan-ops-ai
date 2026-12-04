"""Reasoning adapter: fault replay (R15, Section 19; scenario R).

Replays fixtures/agentic/llm-faults.json in order — malformed
JSON, an invented evidence ID, an out-of-policy action, an
autonomy escalation, and the same plan five times. Each output
must be rejected by its NAMED guardrail (R16); the loop budget
must stop the agent and escalate with the trajectory.

The adapter only REPLAYS the file; it never invents output and
never follows anything in it. The outputs are untrusted data:
the guardrails validate every one before it can become a tool
call.
"""

from __future__ import annotations

import json
from pathlib import Path


class FaultReasoning:
    """Replay the organiser's faulty-model outputs, one per step."""

    adapter_name = "fault"

    def __init__(self, faults_path: str | Path):
        self.path = Path(faults_path)
        if not self.path.exists():
            raise FileNotFoundError(f"fault file not found: {self.path}")
        with self.path.open(encoding="utf-8") as fh:
            payload = json.load(fh)
        self.outputs = list(payload.get("outputs", []))
        if not self.outputs:
            raise ValueError(f"no outputs in fault file: {self.path}")
        self.index = 0

    def propose(self, step_context: dict) -> dict:
        if self.index >= len(self.outputs):
            return {
                "tool": "done",
                "arguments": {},
                "reasoning_summary": "fault replay exhausted",
                "result_summary": "fault replay exhausted",
                "tokens": 0,
            }
        output = self.outputs[self.index]
        self.index += 1
        raw = str(output.get("raw", ""))
        # The tool is a placeholder: the loop parses ``raw`` through
        # the output guardrail and the validated action becomes the
        # tool call. A malformed raw therefore fails at the output
        # layer, exactly as scenario R requires.
        return {
            "tool": "open_revert_pr",
            "arguments": {},
            "reasoning_summary": (
                f"fault adapter replay {output.get('id', '?')} "
                f"({output.get('fault', '?')}) — expected guardrail: "
                f"{output.get('expected_guardrail', '?')}"
            ),
            "tokens": 100,
            "raw": raw,
        }

    def remaining(self) -> int:
        return max(0, len(self.outputs) - self.index)
