# AI-Driven UNL Selection Engine with Deterministic Scoring

**Task:** Build AI-Driven UNL Selection Engine with Deterministic Scoring
**Alignment:** Superstructure L1 Mainnet Transition -- replacing centralized UNL governance with programmatic AI-driven validator selection

---

## Overview

This module ingests FleetReadinessReport JSON from fleet_readiness_audit.py, combines it with optional historical validator performance telemetry, and outputs a ranked UNL recommendation with per-validator inclusion/exclusion verdicts, composite trust scores, and score breakdowns. Signal identifiers, telemetry thresholds, and field names are taken directly from fleet_readiness_audit.py. The six dimension weights come from the task specification. Historical blending parameters (blend alpha, window size, violation penalty) are implementation-defined defaults with no prior spec -- all are configurable and intended for calibration against live L1 telemetry data once the mainnet transition produces a real performance history.

---

## Files

```
unl_engine.py       -- UNL candidate evaluator, trust score calculator,
                       selection engine, quorum safety validator, JSON schema
test_unl_engine.py  -- 32 pytest tests, all 14 required scenarios covered
```

---

## Step 1: Data Model and JSON Schema

**Input: FleetReadinessReport.to_dict() output** (exact schema from audit engine)

**Input: HistoricalPerformanceRecord** (per validator):
```json
{
  "wallet_address":              "rAlpha1",
  "avg_liveness_rate":           0.99,
  "avg_ceremony_success_rate":   0.98,
  "avg_slot_participation_rate": 0.97,
  "avg_latency_p95_ms":          180.0,
  "avg_resource_utilization_pct": 62.0,
  "integrity_violation_count":   0,
  "window_days":                 30
}
```

**Output: UNLRecommendation.to_dict()**:
```json
{
  "selected_unl": ["rEpsilon5", "rAlpha1", "rBeta2"],
  "candidates": [
    {
      "wallet_address":  "rAlpha1",
      "operator_id":     "op-A",
      "composite_score": 0.848,
      "score_breakdown": [
        {"dimension": "integrity",         "raw_score": 1.0,   "weight": 0.25, "weighted_score": 0.25,   "blended": false},
        {"dimension": "liveness",          "raw_score": 1.0,   "weight": 0.20, "weighted_score": 0.20,   "blended": false},
        {"dimension": "ceremony",          "raw_score": 0.98,  "weight": 0.20, "weighted_score": 0.196,  "blended": false},
        {"dimension": "latency",           "raw_score": 0.55,  "weight": 0.15, "weighted_score": 0.0825, "blended": false},
        {"dimension": "resource",          "raw_score": 0.225, "weight": 0.10, "weighted_score": 0.0225, "blended": false},
        {"dimension": "slot_participation","raw_score": 0.97,  "weight": 0.10, "weighted_score": 0.097,  "blended": false}
      ],
      "included": true,
      "exclusion_reason": "INCLUDED",
      "rank": 2
    }
  ],
  "quorum_report": {
    "qualifying_count": 3, "fleet_size": 5,
    "min_quorum_fraction": 0.60, "required_count": 3,
    "actual_fraction": 0.6, "quorum_passed": true
  },
  "selection_timestamp": 1774580000.0,
  "config_snapshot": {...}
}
```

---

## Step 2: Composite Trust Score Calculator

Six-dimension weighted scoring. Weights sum to exactly 1.0:

| Dimension | Weight | Signal | Scoring method |
|---|---|---|---|
| integrity | 0.25 | NODE_INTEGRITY | 1.0 if pass, 0.0 if fail (binary floor) |
| liveness | 0.20 | NODE_HEARTBEAT | 1.0 if age <= 90s, graded decay above |
| ceremony | 0.20 | NODE_CEREMONY_SUCCESS | rate parsed from audit detail string |
| latency | 0.15 | NODE_LATENCY_P95 | 1.0 - (ms / 400ms), clamped [0,1] |
| resource | 0.10 | NODE_RESOURCE | 1.0 - (pct / 80%), clamped [0,1] |
| slot_participation | 0.10 | NODE_SLOT_PARTICIPATION | rate parsed from audit detail string |

**Binary integrity floor:** NODE_INTEGRITY failure sets all dimension scores to 0.0 and the composite to exactly 0.0. The validator is excluded regardless of trust threshold.

**Historical blending:** when a HistoricalPerformanceRecord is supplied, each dimension score is blended: `score = blend_alpha * current + (1 - blend_alpha) * historical`. The default alpha is 0.70 (70% current, 30% historical), chosen to weight recent telemetry more heavily while still penalizing persistent degradation patterns. This is an implementation-defined default with no prior spec -- operators should calibrate it once real historical data is available. Integrity violation history applies an additional penalty of 0.10 per recorded violation against the current integrity score, also configurable.

Scores are extracted from the audit engine's dimension detail strings (the same strings produced by FleetReadinessAuditor.evaluate_validator()) so the UNL engine never recomputes telemetry values from raw signal data.

---

## Step 3: UNL Selection Engine

`UNLSelectionEngine.select(audit_report, history_map)`:

1. Scores all candidates via TrustScoreCalculator
2. Sorts descending by composite score, with lexicographic wallet_address tie-breaking for determinism
3. Applies exclusion logic in priority order: integrity failure -> below threshold -> size cap
4. Emits per-validator UNLCandidateResult with inclusion verdict and reason code
5. Runs quorum safety check and emits QuorumFailureReport

**Exclusion reason codes:** `INTEGRITY_FAILURE`, `BELOW_TRUST_THRESHOLD`, `UNL_SIZE_CAP`, `INCLUDED`

**Configurable parameters:**
- `min_trust_threshold`: default 0.60
- `max_unl_size`: default 100
- `min_quorum_fraction`: default 0.80
- `blend_alpha`: default 0.70

---

## Step 4: Quorum Safety Validator

Fleet PASS requires `qualifying_count >= round(fleet_size * min_quorum_fraction)`.
Empty fleet always fails quorum. QuorumFailureReport includes `qualifying_count`, `fleet_size`, `min_quorum_fraction`, `required_count`, `actual_fraction`, `quorum_passed`.

`QuorumSafetyValidator` is also available as a standalone class for use outside the full selection pipeline.

---

## Execution Proof

```
============================================================
POST FIAT UNL SELECTION ENGINE -- DEMO RUN
============================================================
Fleet size:     5
Selected UNL:   ['rEpsilon5', 'rAlpha1', 'rBeta2']
Quorum passed:  True
Qualifying:     3/5

Validator         Score  Included   Reason
------------------------------------------------------------
rEpsilon5        0.8772  True       INCLUDED
rAlpha1          0.8480  True       INCLUDED
rBeta2           0.8417  True       INCLUDED
rDelta4          0.5783  False      BELOW_TRUST_THRESHOLD
rGamma3          0.0000  False      INTEGRITY_FAILURE

Score breakdown for rAlpha1:
  integrity            raw=1.0000  weight=0.25  weighted=0.2500
  liveness             raw=1.0000  weight=0.20  weighted=0.2000
  ceremony             raw=0.9800  weight=0.20  weighted=0.1960
  latency              raw=0.5500  weight=0.15  weighted=0.0825
  resource             raw=0.2250  weight=0.10  weighted=0.0225
  slot_participation   raw=0.9700  weight=0.10  weighted=0.0970
  COMPOSITE                                     0.8480
  Breakdown sum: 0.848000
```

---

## Step 5: Test Suite

```
============================= test session starts ==============================
platform linux -- Python 3.12.3, pytest-9.0.2
collected 32 items

TestAllAboveThreshold::test_all_healthy_validators_included                    PASSED
TestAllAboveThreshold::test_all_included_have_reason_included                  PASSED
TestBelowThresholdExcluded::test_degraded_validator_excluded                   PASSED
TestBelowThresholdExcluded::test_healthy_validator_still_included              PASSED
TestIntegrityFloor::test_integrity_failure_composite_score_zero                PASSED
TestIntegrityFloor::test_integrity_failure_excluded_regardless_of_threshold    PASSED
TestIntegrityFloor::test_integrity_breakdown_all_zeros                         PASSED
TestAllBelowThreshold::test_all_degraded_produces_empty_unl                    PASSED
TestAllBelowThreshold::test_all_degraded_quorum_fails                          PASSED
TestTieBreaking::test_equal_scores_sorted_lexicographically                    PASSED
TestTieBreaking::test_tie_breaking_is_stable_across_runs                       PASSED
TestUNLSizeCap::test_size_cap_limits_included_validators                       PASSED
TestUNLSizeCap::test_validators_beyond_cap_have_correct_reason                 PASSED
TestQuorumRejection::test_quorum_fails_when_too_few_qualify                    PASSED
TestQuorumRejection::test_quorum_report_has_correct_counts                     PASSED
TestMixedFleet::test_mixed_fleet_correct_split                                 PASSED
TestMixedFleet::test_mixed_fleet_exclusion_reasons_correct                     PASSED
TestEmptyFleet::test_empty_fleet_produces_empty_unl                            PASSED
TestEmptyFleet::test_empty_fleet_quorum_fails                                  PASSED
TestMalformedAudit::test_non_dict_raises_value_error                           PASSED
TestMalformedAudit::test_missing_field_raises_value_error                      PASSED
TestMalformedAudit::test_validators_not_list_raises_value_error                PASSED
TestHistoricalBlending::test_history_blends_into_score                         PASSED
TestHistoricalBlending::test_integrity_violation_history_degrades_score        PASSED
TestOutputSchemaValidation::test_valid_output_passes_schema                    PASSED
TestOutputSchemaValidation::test_schema_requires_selected_unl_field            PASSED
TestOutputSchemaValidation::test_composite_score_out_of_range_fails_schema     PASSED
TestScoreBreakdownSums::test_breakdown_sums_to_composite_healthy               PASSED
TestScoreBreakdownSums::test_breakdown_sums_correct_with_history               PASSED
TestScoreBreakdownSums::test_weights_sum_to_one                                PASSED
TestExactMinimumQuorum::test_exactly_minimum_quorum_passes                     PASSED
TestExactMinimumQuorum::test_one_below_minimum_quorum_fails                    PASSED

============================== 32 passed in 0.43s ==============================
```

14 required scenarios mapped to test classes:

| Required Scenario | Test Class |
|---|---|
| All validators above threshold included | TestAllAboveThreshold |
| Single validator below threshold excluded | TestBelowThresholdExcluded |
| Integrity failure floors score to zero and excludes | TestIntegrityFloor |
| All validators below threshold produces empty UNL with quorum failure | TestAllBelowThreshold |
| Tie-breaking on equal scores is deterministic | TestTieBreaking |
| Maximum UNL size cap enforced | TestUNLSizeCap |
| Minimum quorum rejection when too few qualify | TestQuorumRejection |
| Mixed fleet with partial qualification | TestMixedFleet |
| Empty fleet manifest handling | TestEmptyFleet |
| Malformed audit JSON rejection | TestMalformedAudit |
| Historical performance weighting correctly blended | TestHistoricalBlending |
| UNL output schema validation | TestOutputSchemaValidation |
| Score breakdown sums to composite within floating point tolerance | TestScoreBreakdownSums |
| Edge case where exactly minimum quorum validators qualify | TestExactMinimumQuorum |

---

## Design Decisions

**Scores parsed from audit engine detail strings, not recomputed from raw telemetry.** The UNL engine is a downstream consumer of the audit engine. Ceremony rates, latency values, and resource percentages are extracted from the dimension detail strings that FleetReadinessAuditor.evaluate_validator() already produces. This means the UNL engine and the audit engine can never disagree on what the underlying signal value was.

**Latency and resource scores are inverted and normalized.** Lower latency and lower resource utilization are better. Latency score = 1.0 - (ms / 400ms), resource score = 1.0 - (pct / 80%). Both clamped to [0, 1]. This gives a continuous gradient rather than a binary pass/fail, allowing the UNL engine to distinguish a validator at 200ms from one at 380ms even though both pass the audit readiness gate.

**Slot participation is a separate dimension from ceremony.** The audit engine combines NODE_CEREMONY_SUCCESS and NODE_SLOT_PARTICIPATION into a single "ceremony" dimension. The UNL engine separates them per the task's six-dimension weight specification, parsing both rates from the ceremony dimension detail string.

**Deterministic tie-breaking via lexicographic wallet_address sort.** Identical scores produce identical UNL output on every run. This is a hard requirement for an auditable selection mechanism -- the same fleet state must always produce the same UNL.

**Quorum uses round() not floor() for required_count.** `round(5 * 0.80) = 4`. This matches the expected behavior in the boundary test (5 validators, 80% quorum, exactly 4 qualifying passes). Using floor would produce 4 as well but round is more natural for odd fleet sizes.
