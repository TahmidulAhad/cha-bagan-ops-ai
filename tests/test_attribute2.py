"""Tests for R10 — attribute across sources (Part II).

All tests read the REAL advanced fixtures (fixtures/advanced/) —
no hand-made scenario data — so a test can only pass when the
code ranks the right change from the actual fixture files.

- I: two changes 6 min apart, both ranked, discriminator named.
- J: delayed effect — the 3h-old pool cut is the cause, the
  innocent 5-min-old commit is ruled out, no onset invented.
- K: the flag flip outside Git is found; the later configmap
  patch is ruled out (after the onset).
- L: the mesh is exonerated; the ledger database pool is named.
- M: the pool cut ranks first; the revert is a remediation
  record, never a cause candidate.
- variants: http2 (the binding limit, not the red herring),
  stats-missing (the missing series is a gap), authorship
  (author / merger / bot / service account stay separate).
"""

from __future__ import annotations

from app.core.attribute import (
    MECHANISM_GENUINE_UPSTREAM,
    MECHANISM_POOL_OVERFLOW,
    STATUS_ATTRIBUTED,
    STATUS_NEEDS_REVIEW,
)
from app.core.attribute2 import (
    attribute_advanced,
    classify_errors,
    classify_principal,
    incident_mechanism,
    incident_onset,
    metric_gaps,
    rank_candidates,
)


def _by_id(candidates, candidate_id):
    return [c for c in candidates if c.id == candidate_id]


# ------------------------------------------------------------------
# I — two changes 6 minutes apart

def test_i_pool_commit_ranks_first_with_discriminator(advanced):
    data = advanced.load_advanced("I")
    result = attribute_advanced(data)
    assert result.status == STATUS_ATTRIBUTED
    assert result.mechanism == MECHANISM_POOL_OVERFLOW
    assert result.strength == "supported"
    top = result.top_candidate
    assert top is not None
    assert top.id == "d41c9e0"
    assert top.source == "git"
    assert top.field.endswith("http1MaxPendingRequests")
    assert top.previous == "1024" and top.current == "10"
    assert top.total == 4.0
    # The discriminator names the mechanism in the evidence's
    # own terms: UO at reporter=source vs an application 503.
    assert "UO at reporter=source" in result.discriminator
    assert "no ledger-service SERVER span" in result.discriminator
    # Both changes are ranked — the deploy is listed and ruled
    # out with its reason, not silently dropped.
    by_id = {c.id: c for c in result.candidates}
    deploy = by_id["services"]
    assert deploy.source == "gitops"
    assert deploy.status == "ruled_out"
    assert "pool" in deploy.ruled_out_reason.lower()
    # The fx-cache pool tune is a different object — it scores
    # below the threshold and is never the cause.
    fx = by_id["11aa0c3"]
    assert fx.status == "ranked"
    assert fx.total < 3.0
    # All four sources were searched and are listed.
    sources = {s["source"]: s for s in result.sources_searched}
    assert set(sources) == {"git", "gitops", "k8s_audit", "feature_flag"}
    assert sources["git"]["candidates"] >= 2


def test_i_onset_is_the_commit_point(advanced):
    data = advanced.load_advanced("I")
    classes = classify_errors(data)
    mechanism, top = incident_mechanism(classes)
    assert mechanism == MECHANISM_POOL_OVERFLOW
    assert top is not None
    assert top.response_flags == "UO"
    assert top.reporter == "source"
    point, onset_time = incident_onset(classes)
    assert point == 4290
    assert onset_time is not None and onset_time.startswith("2026-12-03T01:35")


# ------------------------------------------------------------------
# J — delayed effect

def test_j_no_onset_is_invented(advanced):
    data = advanced.load_advanced("J")
    classes = classify_errors(data)
    # No 5xx/429 signal anywhere in the window.
    assert not any(c.is_incident for c in classes)
    assert incident_mechanism(classes) == (None, None)
    assert incident_onset(classes) == (None, None)


def test_j_pool_cut_is_the_cause_and_innocent_commit_ruled_out(advanced):
    data = advanced.load_advanced("J")
    result = attribute_advanced(data)
    # Attributed — but only as "correlated": nothing failed yet,
    # so the cause is not proven by a failure signal.
    assert result.status == STATUS_ATTRIBUTED
    assert result.mechanism is None
    assert result.strength == "correlated"
    top = result.top_candidate
    assert top is not None
    assert top.id == "0be7f11"
    assert top.field.endswith("maxConnections")
    assert top.previous == "200" and top.current == "60"
    assert top.total == 3.0
    assert "not confirmed by a failure signal" in result.reason
    # The innocent 5-minute-old commit is ruled out with its
    # reason — recency is not evidence. It is a version bump on
    # notification-service, which is not on the edge path.
    innocent = _by_id(result.candidates, "77c2d10")
    assert len(innocent) == 1
    assert innocent[0].status == "ruled_out"
    assert "does not touch the pool" in innocent[0].ruled_out_reason
    # The fx-cache pool tune is on a different object.
    fx = _by_id(result.candidates, "11aa0c3")
    assert fx[0].status == "ruled_out"


# ------------------------------------------------------------------
# K — change outside Git

def test_k_flag_flip_found_outside_git(advanced):
    data = advanced.load_advanced("K")
    result = attribute_advanced(data)
    assert result.status == STATUS_ATTRIBUTED
    assert result.mechanism == MECHANISM_GENUINE_UPSTREAM
    top = result.top_candidate
    assert top is not None
    assert top.source == "feature_flag"
    assert top.id == "ledger.strict-idempotency"
    assert top.previous == "off" and top.current == "on"
    assert top.total == 4.0
    # The discriminator names the genuine-upstream evidence.
    assert "SERVER span returned 503" in result.discriminator
    # Every source searched is listed, including the flag source
    # that found the cause and the audit source that did not.
    sources = {s["source"]: s for s in result.sources_searched}
    assert sources["feature_flag"]["candidates"] >= 2
    assert sources["k8s_audit"]["candidates"] >= 1
    assert sources["git"]["candidates"] >= 1


def test_k_later_configmap_patch_ruled_out_after_onset(advanced):
    data = advanced.load_advanced("K")
    result = attribute_advanced(data)
    patch = [c for c in result.candidates if c.source == "k8s_audit"]
    assert len(patch) == 1
    assert patch[0].status == "ruled_out"
    assert "after the error onset" in patch[0].ruled_out_reason
    # No Git commit is the cause in K — the cause lives outside Git.
    git_top = [
        c for c in result.candidates
        if c.source == "git" and c.status == "ranked"
    ]
    assert not git_top


# ------------------------------------------------------------------
# L — cause outside the mesh

def test_l_mesh_exonerated_dependency_named(advanced):
    data = advanced.load_advanced("L")
    result = attribute_advanced(data)
    assert result.status == STATUS_ATTRIBUTED
    assert result.mechanism == MECHANISM_GENUINE_UPSTREAM
    # No change is the cause — the top candidate is None.
    assert result.top_candidate is None
    # The dependency the evidence points at is named.
    dep = result.dependency
    assert dep is not None
    assert dep["object_name"] == "ledger-service/db"
    assert dep["field"] == "db pool.in_use"
    assert dep["new_value"] == "100/100 in use"
    assert dep["db_system"] == "postgresql"
    # The mesh is exonerated with the evidence for it.
    assert len(result.exonerations) == 1
    assert result.exonerations[0]["what"] == "mesh config"
    assert "no DestinationRule" in result.exonerations[0]["reason"]
    assert "SERVER span itself returned 503" in result.exonerations[0]["reason"]
    # Every change event is still listed — ruled out, not hidden.
    assert all(c.status == "ruled_out" for c in result.candidates)


# ------------------------------------------------------------------
# M — the revert is a remediation record

def test_m_pool_cut_ranks_first_revert_is_record(advanced):
    data = advanced.load_advanced("M")
    result = attribute_advanced(data)
    assert result.status == STATUS_ATTRIBUTED
    assert result.mechanism == MECHANISM_POOL_OVERFLOW
    top = result.top_candidate
    assert top is not None
    assert top.id == "aa31b77"
    assert top.current == "20"
    assert top.total == 4.0
    reverts = [c for c in result.candidates if c.status == "revert_record"]
    assert len(reverts) == 1
    assert reverts[0].id == "aa31b78"
    assert reverts[0].current == "200"
    assert "remediation record" in reverts[0].ruled_out_reason
    # The revert is never ranked as a cause.
    assert all(
        c.id != "aa31b78" for c in result.candidates
        if c.status == "ranked"
    )


# ------------------------------------------------------------------
# variants

def test_variant_http2_binding_limit_not_the_red_herring(advanced):
    data = advanced.load_variant("http2.json")
    result = attribute_advanced(data)
    assert result.status == STATUS_ATTRIBUTED
    assert result.mechanism == MECHANISM_POOL_OVERFLOW
    top = result.top_candidate
    assert top is not None
    assert top.id == "7f0d2c4"
    assert top.field.endswith("http2MaxRequests")
    assert top.previous == "1000" and top.current == "50"
    # The same commit's maxConnections change is the red herring.
    red = [
        c for c in result.candidates
        if c.id == "7f0d2c4" and c.field.endswith("maxConnections")
    ]
    assert len(red) == 1
    assert red[0].status == "ruled_out"
    assert "red herring" in red[0].ruled_out_reason


def test_variant_stats_missing_reports_the_gap(advanced):
    data = advanced.load_variant("stats-missing.json")
    result = attribute_advanced(data)
    assert result.status == STATUS_ATTRIBUTED
    assert result.mechanism == MECHANISM_POOL_OVERFLOW
    gaps = metric_gaps(data, result.mechanism)
    missing = [g for g in gaps if "pending_overflow" in g["missing"]]
    assert len(missing) == 1
    # The absence is a collection gap (the matcher excludes the
    # series), never a zero.
    assert "collection gap" in missing[0]["detail"]
    assert "proxyStatsMatcher" in missing[0]["detail"]
    assert result.metric_gaps == gaps


def test_variant_authorship_kept_separate(advanced):
    data = advanced.load_variant("authorship-ambiguity.json")
    result = attribute_advanced(data)
    assert result.status == STATUS_ATTRIBUTED
    top = result.top_candidate
    assert top is not None
    # The real change came through the audit log, not Git.
    assert top.source == "k8s_audit"
    assert top.author == "nadia.islam@kolapata.example"
    assert top.field.endswith("maxConnections")
    assert top.previous == "200" and top.current == "20"
    # The bot commit, the squash-merge and the unsigned commit
    # are all ruled out — and their principals stay separate.
    by_id = {c.id: c for c in result.candidates}
    assert by_id["b0b1c2d"].status == "ruled_out"
    assert classify_principal(by_id["b0b1c2d"].author) == "bot"
    squash = by_id["c3d4e5f"]
    assert squash.status == "ruled_out"
    assert classify_principal(squash.author) == "human"
    assert squash.author != squash.merged_by
    assert classify_principal(squash.merged_by) == "human"
    unsigned = by_id["d6e7f80"]
    assert unsigned.status == "ruled_out"
    assert unsigned.signed is False
    assert classify_principal(unsigned.author) == "unknown"


def test_classify_principal_separates_identities():
    assert classify_principal("farhana.akter@kolapata.example") == "human"
    assert classify_principal("renovate[bot]") == "bot"
    assert classify_principal("cha-bagan-ops-bot@kolapata.example") == "bot"
    assert classify_principal("system:serviceaccount:ops:cha-bagan-ops") == (
        "service_account"
    )
    assert classify_principal("TEAM-PLATFORM") == "team"
    assert classify_principal("unknown <dev@laptop.local>") == "unknown"
    assert classify_principal("") == "unknown"


# ------------------------------------------------------------------
# ranking invariants (hold for every advanced scenario)

def test_ranking_never_uses_recency_as_a_score(advanced):
    """A candidate's total must not grow as it gets newer: the
    score is mechanism + target + temporal (onset cut-off) +
    corroboration only. The 5-minute-old change in J scores
    below the 3-hour-old cause."""
    data = advanced.load_advanced("J")
    classes = classify_errors(data)
    mechanism, _ = incident_mechanism(classes)
    _, onset = incident_onset(classes)
    candidates, _ = rank_candidates(data, mechanism, classes, onset)
    by_id = {c.id: c for c in candidates}
    assert by_id["0be7f11"].total > by_id["77c2d10"].total
    assert by_id["0be7f11"].at < by_id["77c2d10"].at


def test_decline_when_nothing_reaches_the_threshold(advanced):
    """A fixture with no candidate at the threshold declines
    (NEEDS_REVIEW) instead of naming the nearest change — here
    the outlier-partial variant: latency only, no 503s, no
    mechanism-matching change."""
    data = advanced.load_variant("outlier-partial.json")
    result = attribute_advanced(data)
    assert result.status == STATUS_NEEDS_REVIEW
    assert result.top_candidate is None or result.top_candidate.total < 3.0
    assert "declining" in result.reason
    assert result.missing
