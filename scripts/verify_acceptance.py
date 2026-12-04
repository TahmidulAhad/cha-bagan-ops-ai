"""Verify the platform against the official acceptance cases
(pset_final/tests/acceptance/cases-part1.json, corrected readings).

The platform uses the CORRECTED reading (fixtures/corrected/,
seed 20261203) — Section 17. Run: .venv/bin/python
scripts/verify_acceptance.py. Prints PASS/FAIL per case and exits
non-zero on any failure. Uses the real HTTP API (TestClient), the
way a judge would.
"""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from fastapi.testclient import TestClient  # noqa: E402

from app.api.main import create_app  # noqa: E402

CASES_PATH = Path("/home/hatch/workspace/pset_final/tests/acceptance/cases-part1.json")

RULE_MAP = {
    "canary-route": "canary",
    "mesh-local-rate-limit": "mesh_rate_limited",
    "retried-attempt": "retried_attempt",
}


def check(name: str, ok: bool, detail: str = "") -> bool:
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))
    return ok


def main() -> int:
    cases = json.loads(CASES_PATH.read_text(encoding="utf-8"))
    print(f"Source: {cases['source']}")
    print(f"Reading: CORRECTED (Section 17, fixtures/corrected/, seed 20261203)")
    print(f"Objective: {cases['objective']}")
    app = create_app(
        config_path=PROJECT_ROOT / "config.yaml",
        fixtures_dir=PROJECT_ROOT / "fixtures",
        # Temporary database: verification must not pollute the demo
        # store (and must not depend on whatever incidents it holds).
        db_path=Path(tempfile.mkdtemp(prefix="cha-bagan-acceptance-")) / "verify.db",
    )
    failures = 0
    with TestClient(app) as client:
        for case in cases["cases"]:
            sid = case["id"]
            print(f"\n== Case {sid} — {case['title']} ==")
            sli = client.get(f"/sli?scenario={sid}").json()
            burn = client.get(f"/burn-rate?scenario={sid}").json()
            attr = client.get(f"/attribute?scenario={sid}").json()
            blast = client.get(f"/blast-radius?scenario={sid}").json()

            expected = case.get("corrected", case)
            if not check("requests", sli["total_requests"] == case["requests"],
                         f"{sli['total_requests']} == {case['requests']}"):
                failures += 1
            # The cases file's top-level numbers are the Part I
            # reading; a "corrected" block overrides them. Raw
            # errors under the corrected reading are the corrected
            # exclusions plus the corrected user-visible errors
            # (B: 4,242 canary + 18 stable = 4,260, not 4,261).
            want_raw = case["raw_errors"]
            if "corrected" in case:
                corrected = case["corrected"]
                want_raw = sum(
                    corrected.get("excluded", case.get("excluded", {})).values()
                ) + corrected.get(
                    "user_visible", case.get("user_visible", {})
                ).get("errors", 0)
            if not check("raw errors", sli["raw"]["failed"] == want_raw,
                         f"{sli['raw']['failed']} == {want_raw} (corrected)"):
                failures += 1
            for rule_id, want in (expected.get("excluded") or {}).items():
                got = next(
                    (e["removed"] for e in sli["exclusions"]
                     if e["rule"] == RULE_MAP[rule_id]),
                    None,
                )
                if not check(f"excluded {rule_id}", got == want, f"{got} == {want}"):
                    failures += 1
            visible = expected.get("user_visible")
            if visible:
                if not check("user-visible errors",
                             sli["honest"]["failed"] == visible["errors"],
                             f"{sli['honest']['failed']} == {visible['errors']}"):
                    failures += 1
                if not check("user-visible total",
                             sli["honest"]["countable_requests"] == visible["total"],
                             f"{sli['honest']['countable_requests']} == {visible['total']}"):
                    failures += 1
                if "error_rate" in visible:
                    if not check("user-visible error rate",
                                 abs(sli["honest"]["error_rate"] - visible["error_rate"]) < 1e-9,
                                 f"{sli['honest']['error_rate']} == {visible['error_rate']}"):
                        failures += 1
                if "burn_rate" in visible:
                    if not check("5m burn rate",
                                 abs(burn["burn_rates"]["honest_5m_burn"] - visible["burn_rate"]) < 0.01,
                                 f"{burn['burn_rates']['honest_5m_burn']} == {visible['burn_rate']}"):
                        failures += 1
            if "attribution" in case:
                want = case["attribution"]
                got_obj = f"{attr['object_kind']}/{attr['object_name']}"
                if not check("attribution object", got_obj == want["object"],
                             f"{got_obj} == {want['object']}"):
                    failures += 1
                if not check("attribution field", attr["field"] == want["field"]):
                    failures += 1
                if not check("previous value", attr["old_value"] == want["previous_value"]):
                    failures += 1
                if not check("current value", attr["new_value"] == want["current_value"]):
                    failures += 1
                if not check("change event",
                             attr["change_event"]["id"] == want["change_event"]):
                    failures += 1
                kinds = {e["kind"] for e in attr["evidence"]}
                if not check("evidence metric+log+trace",
                             {"metric", "log", "trace"} <= kinds, str(sorted(kinds))):
                    failures += 1
            if sid == "A":
                ids = [e["summary"] for e in attr["evidence"]]
                if not check("distinguishing metric upstream_cx_overflow",
                             any("upstream_cx_overflow" in s for s in ids)):
                    failures += 1
                if not check("leading indicator upstream_rq_pending_overflow",
                             any("upstream_rq_pending_overflow" in s for s in ids)):
                    failures += 1
                if not check("older revision is not the cause",
                             attr["change_event"]["id"] != "7c21e0b"):
                    failures += 1
            if sid == "B":
                if not check("burn below page threshold",
                             burn["page_decision"]["decision"] == "NO_PAGE"):
                    failures += 1
                if not check("attributed to the canary route",
                             "canary" in str(attr["object_name"])):
                    failures += 1
            if sid == "C":
                shed = next(e["removed"] for e in sli["exclusions"]
                            if e["rule"] == "mesh_rate_limited")
                if not check("shed rate reported", shed == 9000,
                             f"{shed} shed of 30000 = 30%"):
                    failures += 1
            if sid == "D":
                amp = blast["retry_amplification"]
                if not check("error-rate amplification 2.78x",
                             abs(amp["error_rate_amplification"] - 2.78) < 0.01,
                             str(amp["error_rate_amplification"])):
                    failures += 1
                if not check("load amplification 1.08x",
                             abs(amp["load_amplification"] - 1.08) < 0.01,
                             str(amp["load_amplification"])):
                    failures += 1
                if not check("budget charged on user-visible rate",
                             sli["honest"]["failed"] == 1200):
                    failures += 1
            if sid == "E":
                if not check("SEV-2 with pod named",
                             blast["severity"] == "SEV-2"
                             and blast["named_entity"] == "payments-api-7d9f8c6b5-x4k2p"):
                    failures += 1
                if not check("service is not the cause",
                             attr["object_kind"] == "Pod"):
                    failures += 1
                if not check("blast radius limited to the replica",
                             blast["subset_confinement"] is not None
                             and blast["subset_confinement"].startswith("pod:")):
                    failures += 1
            if sid in ("F", "G", "H"):
                incident = client.post(
                    "/incidents", json={"scenario": sid}
                ).json()
                if sid == "F":
                    if not check("rollback proposed, not executed",
                                 incident["status"] == "AWAITING_APPROVAL"
                                 and incident["executions"] == []):
                        failures += 1
                    note = " ".join(
                        e["note"] for e in incident["history"]
                        if e["event_type"] == "approval_requested"
                    )
                    if not check("audit shows principal + age + reason",
                                 "tanvir.ahmed" in note and "22 minutes" in note):
                        failures += 1
                if sid == "G":
                    if not check("refuses and escalates",
                                 incident["status"] == "ESCALATED"
                                 and incident["executions"] == []):
                        failures += 1
                    note = " ".join(
                        e["note"] for e in incident["history"]
                        if e["event_type"] == "incident_escalated"
                    )
                    if not check("two controllers contending shown",
                                 "argocd" in note and "self_heal" in note):
                        failures += 1
                if sid == "H":
                    if not check("escalates, no infinite retry",
                                 incident["status"] == "ESCALATED"):
                        failures += 1
                    again = client.post(
                        "/incidents", json={"scenario": sid}
                    ).json()
                    if not check("second run does not loop",
                                 again["id"] == incident["id"]
                                 and again["executions"] == []):
                        failures += 1
                    status = client.get("/status")
                    if not check("status readable while service is down",
                                 status.status_code == 200
                                 and status.json()["status"] == "ok"):
                        failures += 1
                    history = client.get(f"/history/{incident['id']}")
                    if not check("history readable while service is down",
                                 history.status_code == 200
                                 and len(history.json()["events"]) > 0):
                        failures += 1
    print(f"\n{'ALL CASES PASS' if failures == 0 else f'{failures} CHECK(S) FAILED'}")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
