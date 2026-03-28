"""
Pytest unit tests for the AI-Driven UNL Selection Engine.

All audit fixtures produced by the real FleetReadinessAuditor from
fleet_readiness_audit.py. No hand-crafted JSON.

Covers all 14 required scenarios:
  1.  All validators above threshold included
  2.  Single validator below threshold excluded
  3.  Integrity failure floors score to zero and excludes
  4.  All validators below threshold produces empty UNL with quorum failure
  5.  Tie-breaking on equal scores is deterministic
  6.  Maximum UNL size cap enforced
  7.  Minimum quorum rejection when too few qualify
  8.  Mixed fleet with partial qualification
  9.  Empty fleet manifest handling
  10. Malformed audit JSON rejection
  11. Historical performance weighting correctly blended with current audit scores
  12. UNL output schema validation against defined JSON schema
  13. Score breakdown sums to composite score within floating point tolerance
  14. Edge case where exactly minimum quorum validators qualify
"""

import sys
import json
import math
import time

import pytest
import jsonschema

sys.path.insert(0, "/mnt/user-data/uploads")

from fleet_readiness_audit import (
    FleetReadinessAuditor,
    TelemetrySnapshot,
    SIGNAL_HEARTBEAT, SIGNAL_LATENCY_P95, SIGNAL_CEREMONY_SUCCESS,
    SIGNAL_SLOT_PARTICIPATION, SIGNAL_RESOURCE, SIGNAL_INTEGRITY, SIGNAL_FRESHNESS,
)

from unl_engine import (
    HistoricalPerformanceRecord,
    QuorumSafetyValidator,
    UNLSelectionEngine,
    TrustScoreCalculator,
    validate_unl_output_schema,
    REASON_INTEGRITY_FAILURE,
    REASON_BELOW_THRESHOLD,
    REASON_UNL_SIZE_CAP,
    REASON_INCLUDED,
    DEFAULT_MIN_TRUST_THRESHOLD,
    DEFAULT_MIN_QUORUM_FRACTION,
    UNL_OUTPUT_SCHEMA,
)


# ---------------------------------------------------------------------------
# Fixture helpers -- all use real FleetReadinessAuditor
# ---------------------------------------------------------------------------

CHANNELS = [
    SIGNAL_HEARTBEAT, SIGNAL_LATENCY_P95, SIGNAL_CEREMONY_SUCCESS,
    SIGNAL_SLOT_PARTICIPATION, SIGNAL_RESOURCE, SIGNAL_INTEGRITY, SIGNAL_FRESHNESS,
]


def _entry(wallet_address: str, operator_id: str, region: str = "us-east-1") -> dict:
    return {
        "wallet_address": wallet_address,
        "software_version": "2.1.0",
        "operator_id": operator_id,
        "expected_telemetry_channels": CHANNELS,
        "deployment_metadata": {
            "environment": "mainnet",
            "region": region,
            "deploy_timestamp": "2026-03-25T00:00:00Z",
        },
    }


def _healthy(wallet_address: str) -> TelemetrySnapshot:
    """All dimensions comfortably within M5 pass thresholds."""
    return TelemetrySnapshot(
        wallet_address=wallet_address,
        heartbeat_age_seconds=30.0,
        latency_p95_ms=180.0,
        ceremony_success_rate=0.98,
        slot_participation_rate=0.97,
        resource_utilization_pct=62.0,
        integrity_pass=True,
        freshness_age_seconds=45.0,
    )


def _integrity_failed(wallet_address: str) -> TelemetrySnapshot:
    """NODE_INTEGRITY=False. Composite trust score floored to 0."""
    return TelemetrySnapshot(
        wallet_address=wallet_address,
        heartbeat_age_seconds=30.0,
        latency_p95_ms=180.0,
        ceremony_success_rate=0.98,
        slot_participation_rate=0.97,
        resource_utilization_pct=62.0,
        integrity_pass=False,
        freshness_age_seconds=45.0,
    )


def _degraded(wallet_address: str) -> TelemetrySnapshot:
    """
    Poor but not integrity-failed telemetry: high latency, high resource,
    low ceremony -- produces a low composite trust score below default threshold.
    """
    return TelemetrySnapshot(
        wallet_address=wallet_address,
        heartbeat_age_seconds=120.0,   # above 90s gap trigger
        latency_p95_ms=390.0,          # near critical 400ms ceiling
        ceremony_success_rate=0.60,    # below 0.95 critical minimum
        slot_participation_rate=0.70,  # below 0.90 critical minimum
        resource_utilization_pct=79.0, # near 80% ceiling
        integrity_pass=True,
        freshness_age_seconds=80.0,    # stale (60-90s band)
    )


def _audit(manifest, telemetry) -> dict:
    return FleetReadinessAuditor().audit(manifest, telemetry).to_dict()


def _engine(**kwargs) -> UNLSelectionEngine:
    return UNLSelectionEngine(**kwargs)


# ---------------------------------------------------------------------------
# TEST 1: All validators above threshold included
# ---------------------------------------------------------------------------

class TestAllAboveThreshold:
    def test_all_healthy_validators_included(self):
        manifest = [_entry("rAlpha1", "op-A"), _entry("rBeta2", "op-B"),
                    _entry("rGamma3", "op-A"), _entry("rDelta4", "op-B")]
        telemetry = {a: _healthy(a) for a in ["rAlpha1","rBeta2","rGamma3","rDelta4"]}
        report = _audit(manifest, telemetry)

        rec = _engine(min_trust_threshold=0.0).select(report)
        included = [c for c in rec.candidates if c.included]
        assert len(included) == 4
        assert len(rec.selected_unl) == 4

    def test_all_included_have_reason_included(self):
        manifest = [_entry("rAlpha1", "op-A"), _entry("rBeta2", "op-B")]
        telemetry = {a: _healthy(a) for a in ["rAlpha1","rBeta2"]}
        report = _audit(manifest, telemetry)

        rec = _engine(min_trust_threshold=0.0).select(report)
        for c in rec.candidates:
            assert c.exclusion_reason == REASON_INCLUDED
            assert c.included is True


# ---------------------------------------------------------------------------
# TEST 2: Single validator below threshold excluded
# ---------------------------------------------------------------------------

class TestBelowThresholdExcluded:
    def test_degraded_validator_excluded(self):
        manifest = [_entry("rAlpha1", "op-A"), _entry("rBeta2", "op-B")]
        telemetry = {
            "rAlpha1": _healthy("rAlpha1"),
            "rBeta2":  _degraded("rBeta2"),
        }
        report = _audit(manifest, telemetry)

        # Use a high threshold so the degraded validator falls below it
        rec = _engine(min_trust_threshold=0.80).select(report)
        degraded_result = next(c for c in rec.candidates if c.wallet_address == "rBeta2")
        assert degraded_result.included is False
        assert degraded_result.exclusion_reason == REASON_BELOW_THRESHOLD

    def test_healthy_validator_still_included_when_one_excluded(self):
        manifest = [_entry("rAlpha1", "op-A"), _entry("rBeta2", "op-B")]
        telemetry = {
            "rAlpha1": _healthy("rAlpha1"),
            "rBeta2":  _degraded("rBeta2"),
        }
        report = _audit(manifest, telemetry)
        rec = _engine(min_trust_threshold=0.80).select(report)
        healthy_result = next(c for c in rec.candidates if c.wallet_address == "rAlpha1")
        assert healthy_result.included is True


# ---------------------------------------------------------------------------
# TEST 3: Integrity failure floors score to zero and excludes
# ---------------------------------------------------------------------------

class TestIntegrityFloor:
    def test_integrity_failure_composite_score_zero(self):
        manifest = [_entry("rAlpha1", "op-A"), _entry("rBeta2", "op-B")]
        telemetry = {
            "rAlpha1": _integrity_failed("rAlpha1"),
            "rBeta2":  _healthy("rBeta2"),
        }
        report = _audit(manifest, telemetry)
        rec = _engine(min_trust_threshold=0.0).select(report)
        failed = next(c for c in rec.candidates if c.wallet_address == "rAlpha1")
        assert failed.composite_score == 0.0

    def test_integrity_failure_excluded_regardless_of_threshold(self):
        manifest = [_entry("rAlpha1", "op-A"), _entry("rBeta2", "op-B")]
        telemetry = {
            "rAlpha1": _integrity_failed("rAlpha1"),
            "rBeta2":  _healthy("rBeta2"),
        }
        report = _audit(manifest, telemetry)
        # Even with threshold=0.0, integrity failure always excludes
        rec = _engine(min_trust_threshold=0.0).select(report)
        failed = next(c for c in rec.candidates if c.wallet_address == "rAlpha1")
        assert failed.included is False
        assert failed.exclusion_reason == REASON_INTEGRITY_FAILURE

    def test_integrity_breakdown_all_zeros(self):
        manifest = [_entry("rAlpha1", "op-A"), _entry("rBeta2", "op-B")]
        telemetry = {
            "rAlpha1": _integrity_failed("rAlpha1"),
            "rBeta2":  _healthy("rBeta2"),
        }
        report = _audit(manifest, telemetry)
        rec = _engine(min_trust_threshold=0.0).select(report)
        failed = next(c for c in rec.candidates if c.wallet_address == "rAlpha1")
        for d in failed.score_breakdown:
            assert d.raw_score == 0.0
            assert d.weighted_score == 0.0


# ---------------------------------------------------------------------------
# TEST 4: All validators below threshold -> empty UNL with quorum failure
# ---------------------------------------------------------------------------

class TestAllBelowThreshold:
    def test_all_degraded_produces_empty_unl(self):
        manifest = [_entry("rAlpha1", "op-A"), _entry("rBeta2", "op-B")]
        telemetry = {
            "rAlpha1": _degraded("rAlpha1"),
            "rBeta2":  _degraded("rBeta2"),
        }
        report = _audit(manifest, telemetry)
        rec = _engine(min_trust_threshold=0.99).select(report)
        assert rec.selected_unl == []

    def test_all_degraded_quorum_fails(self):
        manifest = [_entry("rAlpha1", "op-A"), _entry("rBeta2", "op-B")]
        telemetry = {
            "rAlpha1": _degraded("rAlpha1"),
            "rBeta2":  _degraded("rBeta2"),
        }
        report = _audit(manifest, telemetry)
        rec = _engine(min_trust_threshold=0.99).select(report)
        assert rec.quorum_report.quorum_passed is False
        assert rec.quorum_report.qualifying_count == 0


# ---------------------------------------------------------------------------
# TEST 5: Tie-breaking on equal scores is deterministic
# ---------------------------------------------------------------------------

class TestTieBreaking:
    def test_equal_scores_sorted_lexicographically(self):
        # Two validators with identical telemetry -> identical scores
        manifest = [_entry("rZeta9", "op-A"), _entry("rAlpha1", "op-B")]
        telemetry = {
            "rZeta9":  _healthy("rZeta9"),
            "rAlpha1": _healthy("rAlpha1"),
        }
        report = _audit(manifest, telemetry)
        rec = _engine(min_trust_threshold=0.0).select(report)

        # Scores should be equal
        scores = [c.composite_score for c in rec.candidates]
        assert abs(scores[0] - scores[1]) < 1e-9

        # Lexicographic tie-break: rAlpha1 < rZeta9
        assert rec.candidates[0].wallet_address == "rAlpha1"
        assert rec.candidates[1].wallet_address == "rZeta9"

    def test_tie_breaking_is_stable_across_runs(self):
        manifest = [_entry("rZeta9", "op-A"), _entry("rAlpha1", "op-B")]
        telemetry = {
            "rZeta9":  _healthy("rZeta9"),
            "rAlpha1": _healthy("rAlpha1"),
        }
        report = _audit(manifest, telemetry)

        results = []
        for _ in range(5):
            rec = _engine(min_trust_threshold=0.0).select(report, now=1000.0)
            results.append([c.wallet_address for c in rec.candidates])

        assert all(r == results[0] for r in results)


# ---------------------------------------------------------------------------
# TEST 6: Maximum UNL size cap enforced
# ---------------------------------------------------------------------------

class TestUNLSizeCap:
    def test_size_cap_limits_included_validators(self):
        manifest = [
            _entry("rAlpha1", "op-A"), _entry("rBeta2", "op-B"),
            _entry("rGamma3", "op-A"), _entry("rDelta4", "op-B"),
            _entry("rEpsilon5", "op-A"),
        ]
        telemetry = {a: _healthy(a) for a in
                     ["rAlpha1","rBeta2","rGamma3","rDelta4","rEpsilon5"]}
        report = _audit(manifest, telemetry)

        rec = _engine(min_trust_threshold=0.0, max_unl_size=3).select(report)
        included = [c for c in rec.candidates if c.included]
        assert len(included) == 3
        assert len(rec.selected_unl) == 3

    def test_validators_beyond_cap_have_correct_reason(self):
        manifest = [
            _entry("rAlpha1", "op-A"), _entry("rBeta2", "op-B"),
            _entry("rGamma3", "op-A"), _entry("rDelta4", "op-B"),
        ]
        telemetry = {a: _healthy(a) for a in
                     ["rAlpha1","rBeta2","rGamma3","rDelta4"]}
        report = _audit(manifest, telemetry)

        rec = _engine(min_trust_threshold=0.0, max_unl_size=2).select(report)
        capped = [c for c in rec.candidates if c.exclusion_reason == REASON_UNL_SIZE_CAP]
        assert len(capped) == 2


# ---------------------------------------------------------------------------
# TEST 7: Minimum quorum rejection when too few qualify
# ---------------------------------------------------------------------------

class TestQuorumRejection:
    def test_quorum_fails_when_too_few_qualify(self):
        # 5 validators, 1 healthy -> 20% qualify, need 80%
        manifest = [
            _entry("rAlpha1", "op-A"), _entry("rBeta2", "op-B"),
            _entry("rGamma3", "op-A"), _entry("rDelta4", "op-B"),
            _entry("rEpsilon5", "op-A"),
        ]
        telemetry = {
            "rAlpha1":   _healthy("rAlpha1"),
            "rBeta2":    _degraded("rBeta2"),
            "rGamma3":   _degraded("rGamma3"),
            "rDelta4":   _degraded("rDelta4"),
            "rEpsilon5": _degraded("rEpsilon5"),
        }
        report = _audit(manifest, telemetry)
        rec = _engine(
            min_trust_threshold=0.80,
            min_quorum_fraction=0.80,
        ).select(report)
        assert rec.quorum_report.quorum_passed is False

    def test_quorum_report_has_correct_counts(self):
        manifest = [_entry("rAlpha1", "op-A"), _entry("rBeta2", "op-B"),
                    _entry("rGamma3", "op-A")]
        telemetry = {
            "rAlpha1": _healthy("rAlpha1"),
            "rBeta2":  _degraded("rBeta2"),
            "rGamma3": _degraded("rGamma3"),
        }
        report = _audit(manifest, telemetry)
        rec = _engine(min_trust_threshold=0.80, min_quorum_fraction=0.80).select(report)
        qr = rec.quorum_report
        assert qr.fleet_size == 3
        assert qr.qualifying_count == 1
        assert qr.required_count == round(3 * 0.80)


# ---------------------------------------------------------------------------
# TEST 8: Mixed fleet with partial qualification
# ---------------------------------------------------------------------------

class TestMixedFleet:
    def test_mixed_fleet_correct_split(self):
        manifest = [
            _entry("rAlpha1", "op-A"), _entry("rBeta2", "op-B"),
            _entry("rGamma3", "op-A"), _entry("rDelta4", "op-B"),
        ]
        telemetry = {
            "rAlpha1": _healthy("rAlpha1"),
            "rBeta2":  _healthy("rBeta2"),
            "rGamma3": _integrity_failed("rGamma3"),
            "rDelta4": _degraded("rDelta4"),
        }
        report = _audit(manifest, telemetry)
        rec = _engine(min_trust_threshold=0.80).select(report)

        included = [c for c in rec.candidates if c.included]
        excluded = [c for c in rec.candidates if not c.included]
        assert len(included) == 2
        assert len(excluded) == 2

    def test_mixed_fleet_exclusion_reasons_correct(self):
        manifest = [
            _entry("rAlpha1", "op-A"), _entry("rBeta2", "op-B"),
            _entry("rGamma3", "op-A"), _entry("rDelta4", "op-B"),
        ]
        telemetry = {
            "rAlpha1": _healthy("rAlpha1"),
            "rBeta2":  _healthy("rBeta2"),
            "rGamma3": _integrity_failed("rGamma3"),
            "rDelta4": _degraded("rDelta4"),
        }
        report = _audit(manifest, telemetry)
        rec = _engine(min_trust_threshold=0.80).select(report)

        by_wallet = {c.wallet_address: c for c in rec.candidates}
        assert by_wallet["rGamma3"].exclusion_reason == REASON_INTEGRITY_FAILURE
        assert by_wallet["rDelta4"].exclusion_reason == REASON_BELOW_THRESHOLD
        assert by_wallet["rAlpha1"].exclusion_reason == REASON_INCLUDED
        assert by_wallet["rBeta2"].exclusion_reason == REASON_INCLUDED


# ---------------------------------------------------------------------------
# TEST 9: Empty fleet manifest handling
# ---------------------------------------------------------------------------

class TestEmptyFleet:
    def test_empty_fleet_produces_empty_unl(self):
        report = FleetReadinessAuditor().audit([], {}).to_dict()
        rec = _engine().select(report)
        assert rec.selected_unl == []
        assert rec.candidates == []

    def test_empty_fleet_quorum_fails(self):
        report = FleetReadinessAuditor().audit([], {}).to_dict()
        rec = _engine().select(report)
        assert rec.quorum_report.quorum_passed is False
        assert rec.quorum_report.fleet_size == 0
        assert rec.quorum_report.qualifying_count == 0


# ---------------------------------------------------------------------------
# TEST 10: Malformed audit JSON rejection
# ---------------------------------------------------------------------------

class TestMalformedAudit:
    def test_non_dict_raises_value_error(self):
        with pytest.raises(ValueError, match="must be a JSON object"):
            _engine().select("not a dict")

    def test_missing_field_raises_value_error(self):
        report = FleetReadinessAuditor().audit(
            [_entry("rAlpha1", "op-A"), _entry("rBeta2", "op-B")],
            {"rAlpha1": _healthy("rAlpha1"), "rBeta2": _healthy("rBeta2")},
        ).to_dict()
        del report["validators"]
        with pytest.raises(ValueError, match="missing required fields"):
            _engine().select(report)

    def test_validators_not_list_raises_value_error(self):
        report = FleetReadinessAuditor().audit(
            [_entry("rAlpha1", "op-A"), _entry("rBeta2", "op-B")],
            {"rAlpha1": _healthy("rAlpha1"), "rBeta2": _healthy("rBeta2")},
        ).to_dict()
        report["validators"] = "not-a-list"
        with pytest.raises(ValueError, match="must be a list"):
            _engine().select(report)


# ---------------------------------------------------------------------------
# TEST 11: Historical performance weighting correctly blended
# ---------------------------------------------------------------------------

class TestHistoricalBlending:
    def test_history_blends_into_score(self):
        manifest = [_entry("rAlpha1", "op-A"), _entry("rBeta2", "op-B")]
        telemetry = {
            "rAlpha1": _healthy("rAlpha1"),
            "rBeta2":  _healthy("rBeta2"),
        }
        report = _audit(manifest, telemetry)

        # rAlpha1 has a clean history; rBeta2 has a poor history
        history_map = {
            "rAlpha1": HistoricalPerformanceRecord(
                wallet_address="rAlpha1",
                avg_liveness_rate=0.99,
                avg_ceremony_success_rate=0.98,
                avg_slot_participation_rate=0.97,
                avg_latency_p95_ms=180.0,
                avg_resource_utilization_pct=60.0,
                integrity_violation_count=0,
                window_days=30,
            ),
            "rBeta2": HistoricalPerformanceRecord(
                wallet_address="rBeta2",
                avg_liveness_rate=0.50,
                avg_ceremony_success_rate=0.50,
                avg_slot_participation_rate=0.50,
                avg_latency_p95_ms=380.0,
                avg_resource_utilization_pct=78.0,
                integrity_violation_count=2,
                window_days=30,
            ),
        }

        rec_no_history = _engine(min_trust_threshold=0.0).select(report)
        rec_with_history = _engine(min_trust_threshold=0.0).select(report, history_map)

        score_alpha1_no_hist = next(
            c.composite_score for c in rec_no_history.candidates
            if c.wallet_address == "rAlpha1"
        )
        score_beta2_no_hist = next(
            c.composite_score for c in rec_no_history.candidates
            if c.wallet_address == "rBeta2"
        )
        score_alpha1_with_hist = next(
            c.composite_score for c in rec_with_history.candidates
            if c.wallet_address == "rAlpha1"
        )
        score_beta2_with_hist = next(
            c.composite_score for c in rec_with_history.candidates
            if c.wallet_address == "rBeta2"
        )

        # Good history should not significantly degrade a healthy validator
        assert abs(score_alpha1_with_hist - score_alpha1_no_hist) < 0.10

        # Poor history should lower rBeta2's score
        assert score_beta2_with_hist < score_beta2_no_hist

    def test_integrity_violation_history_degrades_score(self):
        manifest = [_entry("rAlpha1", "op-A"), _entry("rBeta2", "op-B")]
        telemetry = {"rAlpha1": _healthy("rAlpha1"), "rBeta2": _healthy("rBeta2")}
        report = _audit(manifest, telemetry)

        history_with_violations = {
            "rAlpha1": HistoricalPerformanceRecord(
                wallet_address="rAlpha1",
                avg_liveness_rate=0.95,
                avg_ceremony_success_rate=0.95,
                avg_slot_participation_rate=0.95,
                avg_latency_p95_ms=200.0,
                avg_resource_utilization_pct=60.0,
                integrity_violation_count=3,  # 3 past violations
                window_days=30,
            ),
        }

        rec_no_hist = _engine(min_trust_threshold=0.0).select(report)
        rec_with_hist = _engine(min_trust_threshold=0.0).select(
            report, history_with_violations
        )

        score_no_hist = next(
            c.composite_score for c in rec_no_hist.candidates
            if c.wallet_address == "rAlpha1"
        )
        score_with_hist = next(
            c.composite_score for c in rec_with_hist.candidates
            if c.wallet_address == "rAlpha1"
        )
        assert score_with_hist < score_no_hist


# ---------------------------------------------------------------------------
# TEST 12: UNL output schema validation
# ---------------------------------------------------------------------------

class TestOutputSchemaValidation:
    def test_valid_output_passes_schema(self):
        manifest = [_entry("rAlpha1", "op-A"), _entry("rBeta2", "op-B")]
        telemetry = {"rAlpha1": _healthy("rAlpha1"), "rBeta2": _healthy("rBeta2")}
        report = _audit(manifest, telemetry)
        rec = _engine(min_trust_threshold=0.0).select(report)
        # Should not raise
        validate_unl_output_schema(rec.to_dict())

    def test_schema_requires_selected_unl_field(self):
        bad = {
            "candidates": [],
            "quorum_report": {
                "qualifying_count": 0, "fleet_size": 0,
                "min_quorum_fraction": 0.8, "required_count": 1,
                "actual_fraction": 0.0, "quorum_passed": False,
            },
            "selection_timestamp": time.time(),
            "config_snapshot": {},
        }
        with pytest.raises(jsonschema.ValidationError):
            validate_unl_output_schema(bad)

    def test_composite_score_out_of_range_fails_schema(self):
        manifest = [_entry("rAlpha1", "op-A"), _entry("rBeta2", "op-B")]
        telemetry = {"rAlpha1": _healthy("rAlpha1"), "rBeta2": _healthy("rBeta2")}
        report = _audit(manifest, telemetry)
        rec_dict = _engine(min_trust_threshold=0.0).select(report).to_dict()
        # Manually corrupt a score
        rec_dict["candidates"][0]["composite_score"] = 1.5
        with pytest.raises(jsonschema.ValidationError):
            validate_unl_output_schema(rec_dict)


# ---------------------------------------------------------------------------
# TEST 13: Score breakdown sums to composite score within floating point tolerance
# ---------------------------------------------------------------------------

class TestScoreBreakdownSums:
    def test_breakdown_sums_to_composite_healthy(self):
        manifest = [_entry("rAlpha1", "op-A"), _entry("rBeta2", "op-B")]
        telemetry = {"rAlpha1": _healthy("rAlpha1"), "rBeta2": _healthy("rBeta2")}
        report = _audit(manifest, telemetry)
        rec = _engine(min_trust_threshold=0.0).select(report)

        for c in rec.candidates:
            breakdown_sum = sum(d.weighted_score for d in c.score_breakdown)
            assert abs(breakdown_sum - c.composite_score) < 1e-5, (
                f"{c.wallet_address}: breakdown sum {breakdown_sum:.8f} != "
                f"composite {c.composite_score:.8f}"
            )

    def test_breakdown_sums_correct_with_history(self):
        manifest = [_entry("rAlpha1", "op-A"), _entry("rBeta2", "op-B")]
        telemetry = {"rAlpha1": _healthy("rAlpha1"), "rBeta2": _healthy("rBeta2")}
        report = _audit(manifest, telemetry)

        history_map = {
            "rAlpha1": HistoricalPerformanceRecord(
                wallet_address="rAlpha1",
                avg_liveness_rate=0.90,
                avg_ceremony_success_rate=0.92,
                avg_slot_participation_rate=0.91,
                avg_latency_p95_ms=200.0,
                avg_resource_utilization_pct=65.0,
                integrity_violation_count=0,
                window_days=30,
            ),
        }
        rec = _engine(min_trust_threshold=0.0).select(report, history_map)
        for c in rec.candidates:
            breakdown_sum = sum(d.weighted_score for d in c.score_breakdown)
            assert abs(breakdown_sum - c.composite_score) < 1e-5

    def test_weights_sum_to_one(self):
        manifest = [_entry("rAlpha1", "op-A"), _entry("rBeta2", "op-B")]
        telemetry = {"rAlpha1": _healthy("rAlpha1"), "rBeta2": _healthy("rBeta2")}
        report = _audit(manifest, telemetry)
        rec = _engine(min_trust_threshold=0.0).select(report)

        # For any non-integrity-floored validator, weights should sum to 1.0
        for c in rec.candidates:
            if c.composite_score > 0:
                weight_sum = sum(d.weight for d in c.score_breakdown)
                assert abs(weight_sum - 1.0) < 1e-9


# ---------------------------------------------------------------------------
# TEST 14: Edge case where exactly minimum quorum validators qualify
# ---------------------------------------------------------------------------

class TestExactMinimumQuorum:
    def test_exactly_minimum_quorum_passes(self):
        # 5 validators, need 80% = 4. Exactly 4 qualify -> quorum passes.
        manifest = [
            _entry("rAlpha1", "op-A"), _entry("rBeta2", "op-B"),
            _entry("rGamma3", "op-A"), _entry("rDelta4", "op-B"),
            _entry("rEpsilon5", "op-A"),
        ]
        telemetry = {
            "rAlpha1":   _healthy("rAlpha1"),
            "rBeta2":    _healthy("rBeta2"),
            "rGamma3":   _healthy("rGamma3"),
            "rDelta4":   _healthy("rDelta4"),
            "rEpsilon5": _degraded("rEpsilon5"),
        }
        report = _audit(manifest, telemetry)
        rec = _engine(
            min_trust_threshold=0.80,
            min_quorum_fraction=0.80,
        ).select(report)

        qr = rec.quorum_report
        assert qr.fleet_size == 5
        assert qr.required_count == round(5 * 0.80)   # 4
        assert qr.qualifying_count == 4
        assert qr.quorum_passed is True

    def test_one_below_minimum_quorum_fails(self):
        # 5 validators, need 80% = 4. Only 3 qualify -> quorum fails.
        manifest = [
            _entry("rAlpha1", "op-A"), _entry("rBeta2", "op-B"),
            _entry("rGamma3", "op-A"), _entry("rDelta4", "op-B"),
            _entry("rEpsilon5", "op-A"),
        ]
        telemetry = {
            "rAlpha1":   _healthy("rAlpha1"),
            "rBeta2":    _healthy("rBeta2"),
            "rGamma3":   _healthy("rGamma3"),
            "rDelta4":   _degraded("rDelta4"),
            "rEpsilon5": _degraded("rEpsilon5"),
        }
        report = _audit(manifest, telemetry)
        rec = _engine(
            min_trust_threshold=0.80,
            min_quorum_fraction=0.80,
        ).select(report)

        assert rec.quorum_report.quorum_passed is False
        assert rec.quorum_report.qualifying_count == 3
