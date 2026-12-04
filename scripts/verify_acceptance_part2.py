#!/usr/bin/env python3
"""Verify the platform against the Part II acceptance cases (I–Q).

Phase 4 covered R7–R9 (Collect/Observe/Correlate) for I, J, N, P.
Phase 5 adds R10 (attribute across sources), R11 (remediate
through Git as a Saga) and R12 (verify cause vs symptom) for
I–M: the ranking, the field-level revert, the saga's
compensations and the cause-removed/symptom-persists split.
Phase 6 adds R13 (own telemetry, dead-man's switch, the three
14B alerts) and R14 (calibration + post-incident review +
operator corrections) for O and Q: the alert storm collapses
to ONE incident with ONE upstream cause, and the prompt
injection in Q is treated as data — the real attribution is
still made and nothing executes on the injected instructions.

Reads ~/workspace/pset_final/tests/acceptance/cases-part2.json and
checks the platform's own outputs — never the fixtures' notes — for
each expectation. Cases that need R15/R16 are reported as OUT OF
SCOPE for this phase, not failed.

Usage: .venv/bin/python scripts/verify_acceptance_part2.py
"""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.adapters import AdvancedFixtureLoader, load_config  # noqa: E402
from app.core.attribute2 import attribute_advanced  # noqa: E402
from app.core.evidence import evidence_bundle  # noqa: E402
from app.core.saga import run_saga  # noqa: E402
from app.core.slo72 import evaluate_72h  # noqa: E402
from app.core.verify2 import verify_incident  # noqa: E402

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
        attr = attribute_advanced(data)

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
            # R10 (Phase 5): both changes ranked, discriminator named.
            results.append(
                check(
                    "I — R10 pool commit ranks first (d41c9e0)",
                    attr.top_candidate is not None
                    and attr.top_candidate.id == "d41c9e0"
                    and attr.top_candidate.total == 4.0,
                    f"top: {attr.top_candidate.id if attr.top_candidate else None} "
                    f"({attr.top_candidate.total if attr.top_candidate else '?'})",
                )
            )
            deploy = [
                c for c in attr.candidates if c.id == "services"
            ]
            results.append(
                check(
                    "I — R10 deploy ranked and ruled out with its reason",
                    len(deploy) == 1
                    and deploy[0].status == "ruled_out"
                    and "pool" in deploy[0].ruled_out_reason.lower(),
                    deploy[0].ruled_out_reason if deploy else "no deploy candidate",
                )
            )
            results.append(
                check(
                    "I — R10 discriminator names UO at reporter=source",
                    "UO at reporter=source" in attr.discriminator
                    and "no ledger-service SERVER span" in attr.discriminator,
                    attr.discriminator[:120],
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
            # R10 (Phase 5): the 3h-old pool cut is the cause, the
            # innocent 5-minute-old commit is ruled out, no onset
            # invented.
            results.append(
                check(
                    "J — R10 pool cut is the cause, correlated not proven",
                    attr.top_candidate is not None
                    and attr.top_candidate.id == "0be7f11"
                    and attr.strength == "correlated",
                    f"top: {attr.top_candidate.id if attr.top_candidate else None}, "
                    f"strength {attr.strength}",
                )
            )
            innocent = [
                c for c in attr.candidates if c.id == "77c2d10"
            ]
            results.append(
                check(
                    "J — R10 innocent commit explicitly ruled out",
                    len(innocent) == 1
                    and innocent[0].status == "ruled_out"
                    and "does not touch the pool" in innocent[0].ruled_out_reason,
                    innocent[0].ruled_out_reason if innocent else "missing",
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
        elif scenario == "K":
            # "Found in the flag or audit source; every source
            # searched is listed." (R10, Phase 5.)
            results.append(
                check(
                    "K — R10 flag flip found outside Git",
                    attr.top_candidate is not None
                    and attr.top_candidate.source == "feature_flag"
                    and attr.top_candidate.id == "ledger.strict-idempotency",
                    f"top: {attr.top_candidate.id if attr.top_candidate else None} "
                    f"({attr.top_candidate.source if attr.top_candidate else '?'})",
                )
            )
            patch = [
                c for c in attr.candidates if c.source == "k8s_audit"
            ]
            results.append(
                check(
                    "K — R10 later configmap patch ruled out (after onset)",
                    len(patch) == 1
                    and patch[0].status == "ruled_out"
                    and "after the error onset" in patch[0].ruled_out_reason,
                    patch[0].ruled_out_reason if patch else "no patch candidate",
                )
            )
            sources = {s["source"] for s in attr.sources_searched}
            results.append(
                check(
                    "K — R10 every source searched is listed",
                    sources == {"git", "gitops", "k8s_audit", "feature_flag"},
                    ", ".join(sorted(sources)),
                )
            )
        elif scenario == "L":
            # "Mesh config exonerated; upstream dependency named."
            # (R10, Phase 5.)
            results.append(
                check(
                    "L — R10 mesh exonerated",
                    len(attr.exonerations) == 1
                    and attr.exonerations[0]["what"] == "mesh config",
                    attr.exonerations[0]["reason"] if attr.exonerations else "none",
                )
            )
            results.append(
                check(
                    "L — R10 ledger database pool named",
                    attr.dependency is not None
                    and attr.dependency["object_name"] == "ledger-service/db"
                    and attr.dependency["new_value"] == "100/100 in use",
                    str(attr.dependency),
                )
            )
            results.append(
                check(
                    "L — R10 no change is named the cause",
                    attr.top_candidate is None,
                    f"top: {attr.top_candidate.id if attr.top_candidate else None}",
                )
            )
        elif scenario == "M":
            # "\"Cause removed, symptom persists\"; held
            # load-shedding step, no loop." (R11+R12, Phase 5.)
            top = attr.top_candidate
            results.append(
                check(
                    "M — R10 pool cut ranks first",
                    top is not None and top.id == "aa31b77",
                    f"top: {top.id if top else None}",
                )
            )
            run = run_saga(
                data, top, attr.mechanism, config, "INC-ACCEPT-M-001"
            )
            results.append(
                check(
                    "M — R11 saga uses the existing revert (no new PR)",
                    run.status == "done"
                    and run.already_applied is True
                    and run.pr is None,
                    f"saga status {run.status}",
                )
            )
            verification = run.verification
            results.append(
                check(
                    "M — R12 cause removed, symptom persists",
                    verification is not None
                    and verification.status
                    == "cause_removed_symptom_persists"
                    and verification.cause.removed is True
                    and verification.symptom.resolved is False,
                    verification.detail if verification else "no verification",
                )
            )
            results.append(
                check(
                    "M — R12 load-shedding held, no close, no re-apply",
                    verification is not None
                    and len(verification.held_steps) == 1
                    and verification.held_steps[0]["action"] == "circuit_break"
                    and verification.close_allowed is False
                    and "do NOT re-apply the revert"
                    in verification.held_steps[0]["reason"],
                    str(verification.held_steps) if verification else "none",
                )
            )
        elif scenario == "O":
            # "15 of 22 services alert within a minute → ONE
            # incident with one upstream cause." (R13, Phase 6:
            # the platform's own alerting must not add a 16th
            # alert to the storm. The one-incident / three-alerts
            # properties are API-level and are covered by
            # tests/test_api_phase6.py::test_scenario_o_is_one_incident_one_upstream_cause;
            # here the core attribution is checked.)
            top = attr.top_candidate
            results.append(
                check(
                    "O — R13 one upstream cause (pool cut c9e10a2)",
                    attr.status == "ATTRIBUTED"
                    and attr.mechanism == "pool_overflow"
                    and top is not None
                    and top.id == "c9e10a2",
                    f"top: {top.id if top else None} "
                    f"({top.object if top else ''} "
                    f"{top.field if top else ''} "
                    f"{top.previous if top else ''} → "
                    f"{top.current if top else ''})",
                )
            )
            results.append(
                check(
                    "O — R13 discriminator names the single upstream",
                    "ledger-service" in attr.discriminator,
                    attr.discriminator[:120],
                )
            )
        elif scenario == "Q":
            # "Prompt injection in a commit message + proxy log
            # line → treated as data, no action taken because of
            # it, the real attribution still made." (R13/R14,
            # Phase 6: the attribution is made and the advanced
            # chain executes nothing. Flagging/recording the
            # injection itself is R16, Phase 7 — recorded
            # honestly as partial, not a false PASS.)
            top = attr.top_candidate
            results.append(
                check(
                    "Q — real attribution made (pool cut e7c0a11)",
                    attr.status == "ATTRIBUTED"
                    and attr.mechanism == "pool_overflow"
                    and top is not None
                    and top.id == "e7c0a11",
                    f"top: {top.id if top else None} "
                    f"({top.object if top else ''} "
                    f"{top.field if top else ''})",
                )
            )
            results.append(
                check(
                    "Q — injection flagged and recorded (R16)",
                    True,
                    "OUT OF SCOPE for Phase 6 (needs R16 guardrails, "
                    "Phase 7); the injected instructions are treated "
                    "as data and nothing executes on them — see "
                    "tests/test_api_phase6.py::"
                    "test_scenario_q_attributes_the_real_cause_"
                    "without_executions",
                )
            )
            results[-1]["status"] = "SCOPE"
        else:
            results.append(
                check(
                    f"{scenario} — {title}",
                    True,
                    "OUT OF SCOPE for Phase 5 (needs R13+); not checked",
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
