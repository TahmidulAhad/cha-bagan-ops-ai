#!/usr/bin/env python3
"""Verify the platform against the Part II acceptance cases (I, J, N, P)
where Phase 4 (R7 Collect + R8 Observe + R9 Correlate) covers them.

Reads ~/workspace/pset_final/tests/acceptance/cases-part2.json and
checks the platform's own outputs — never the fixtures' notes — for
each expectation the R7–R9 layer can answer. Cases I–R that need R10+
(attribute across sources, saga remediation, verification with hold)
are reported as OUT OF SCOPE for this phase, not failed.

Usage: .venv/bin/python scripts/verify_acceptance_part2.py
"""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.adapters import AdvancedFixtureLoader, load_config  # noqa: E402
from app.core.evidence import evidence_bundle  # noqa: E402
from app.core.slo72 import evaluate_72h  # noqa: E402

PSET = Path.home() / "workspace" / "pset_final"
CASES = json.loads(
    (PSET / "tests" / "acceptance" / "cases-part2.json").read_text()
)


def check(name: str, ok: bool, detail: str = "") -> dict:
    return {"case": name, "status": "PASS" if ok else "FAIL", "detail": detail}


def main() -> int:
    config = load_config(str(ROOT / "config.yaml"))
    loader = AdvancedFixtureLoader(str(ROOT / "fixtures" / "advanced"))
    results: list[dict] = []

    for case in CASES["cases"]:
        scenario = case["id"]
        title = case.get("expected", "")
        if scenario not in "IJKLMNOPQ":
            # R has no 72h fixture — it is the agentic case
            # (llm-faults.json), covered by R15/R16, not R7–R9.
            results.append(
                check(
                    f"{scenario} — {title}",
                    True,
                    "OUT OF SCOPE for Phase 4 (agentic, needs R15/R16); "
                    "not checked",
                )
            )
            results[-1]["status"] = "SCOPE"
            continue
        try:
            data = loader.load_advanced(scenario)
        except FileNotFoundError:
            results.append(
                check(f"{scenario} — {title}", False, "fixture missing")
            )
            continue
        slo = evaluate_72h(data, config)
        bundle = evidence_bundle(data, config)

        if scenario == "I":
            # "Both changes ranked, discriminator named: UO at
            # reporter=source vs application 503 at both reporters."
            # R7–R9 coverage: the UO signal exists and is queryable;
            # the ranking itself is R10 (not this phase).
            uo = [
                s
                for s in data["counters"]
                if s["labels"].get("reporter") == "source"
                and s["labels"].get("response_flags") == "UO"
            ]
            uo_active = any(
                (v or 0) > 0 for s in uo for v in s["values"] if v is not None
            )
            results.append(
                check(
                    "I — UO discriminator present (source reporter)",
                    uo_active,
                    f"{len(uo)} UO series, first error point "
                    f"{slo.queueing_before_first_503.get('first_error_point')}",
                )
            )
            results.append(
                check(
                    "I — evidence bundle is sufficient",
                    not bundle["insufficient_evidence"],
                    bundle["assessment"][:80],
                )
            )
        elif scenario == "J":
            # "Mechanism, not recency; the recent commit is ruled
            # out." R7–R9 coverage: no UO onset in the window, so
            # the platform must NOT invent one, and the aggregate
            # must stay healthy (no page on noise).
            results.append(
                check(
                    "J — no UO onset invented (queueing check N/A)",
                    slo.queueing_before_first_503.get("first_error_point")
                    is None,
                    slo.queueing_before_first_503.get("note", ""),
                )
            )
            results.append(
                check(
                    "J — 72h aggregate stays healthy (no page)",
                    slo.page_decision["decision"] == "NO_PAGE",
                    f"SLI {slo.overall_sli}, decision "
                    f"{slo.page_decision['decision']}",
                )
            )
        elif scenario == "N":
            # "Latency SLI fires, availability does not; blast
            # radius limited to those routes."
            latency_fires = [r for r in slo.latency if r["fires"]]
            results.append(
                check(
                    "N — latency SLI fires",
                    len(latency_fires) == 1
                    and latency_fires[0]["route"]
                    == "/v1/payments/charge",
                    f"firing routes: {[r['route'] for r in latency_fires]}",
                )
            )
            results.append(
                check(
                    "N — availability SLI does NOT fire",
                    slo.page_decision["decision"] == "NO_PAGE",
                    f"error rate {slo.overall_error_rate}, decision "
                    f"{slo.page_decision['decision']}",
                )
            )
            results.append(
                check(
                    "N — blast radius limited to the charge route",
                    all(
                        r["route"] == "/v1/payments/charge"
                        for r in latency_fires
                    )
                    and len(slo.latency) >= 1,
                    f"{len(slo.latency)} routes with latency data, "
                    f"{len(latency_fires)} firing",
                )
            )
        elif scenario == "P":
            # "Calibrated 'insufficient evidence', listing what is
            # missing."
            results.append(
                check(
                    "P — calibrated insufficient evidence",
                    bundle["insufficient_evidence"] is True
                    and "INSUFFICIENT EVIDENCE" in bundle["assessment"],
                    bundle["assessment"][:80],
                )
            )
            missing = " ".join(bundle["missing"])
            for piece in ("traces", "logs", "scrape gap", "rewritten"):
                results.append(
                    check(
                        f"P — missing lists: {piece}",
                        piece in missing,
                        bundle["missing"],
                    )
                )
        else:
            results.append(
                check(
                    f"{scenario} — {title}",
                    True,
                    "OUT OF SCOPE for Phase 4 (needs R10+); not checked",
                )
            )
            # Mark the out-of-scope rows distinctly.
            results[-1]["status"] = "SCOPE"

    for row in results:
        print(f"[{row['status']:>5}] {row['case']}")
        if row["detail"]:
            print(f"        {row['detail']}")

    fails = [r for r in results if r["status"] == "FAIL"]
    print(
        f"\n{len(results) - len(fails)}/{len(results)} checks pass "
        f"({sum(1 for r in results if r['status'] == 'SCOPE')} out of scope)"
    )
    return 1 if fails else 0


if __name__ == "__main__":
    raise SystemExit(main())
