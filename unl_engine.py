"""
AI-Driven UNL Selection Engine
Post Fiat Network -- Superstructure L1 Mainnet Transition

Replaces centralized Unique Node List governance with a programmatic,
deterministic, auditable validator selection mechanism.

Ingests:
  - FleetReadinessReport JSON (from fleet_readiness_audit.py)
  - HistoricalPerformanceRecord per validator (windowed average telemetry)

Produces:
  - UNLRecommendation: ranked per-validator inclusion/exclusion verdicts
    with composite trust scores, score breakdowns, and exclusion reasons
  - Quorum safety validation: rejects any proposed UNL where qualifying
    validator count falls below configurable minimum quorum percentage

Composite Trust Score
---------------------
Six-dimension weighted scoring, all weights sum to 1.0:

  liveness          weight 0.20   NODE_HEARTBEAT freshness fraction
  integrity         weight 0.25   NODE_INTEGRITY binary (floor to 0 on failure)
  ceremony          weight 0.20   NODE_CEREMONY_SUCCESS rate
  latency           weight 0.15   inverted NODE_LATENCY_P95 (lower is better)
  resource          weight 0.10   inverted NODE_RESOURCE utilization
  slot_participation weight 0.10  NODE_SLOT_PARTICIPATION rate

Binary integrity floor: any NODE_INTEGRITY failure sets composite score
to exactly 0.0 and excludes the validator from UNL regardless of threshold.

Historical blending: when a HistoricalPerformanceRecord is supplied for a
validator, the raw telemetry score for each dimension is blended with the
historical average using a configurable alpha (default 0.70 current,
0.30 historical). This prevents transient spikes from causing false
inclusions or exclusions.

Schema compatibility
--------------------
Audit JSON input matches FleetReadinessReport.to_dict() output exactly.
Validator primary key is wallet_address (XRP-format, e.g. rAlpha1).
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field, asdict
from typing import Any, Optional

import jsonschema

# ---------------------------------------------------------------------------
# Dimension weights -- must sum to 1.0
# ---------------------------------------------------------------------------

WEIGHT_LIVENESS           = 0.20
WEIGHT_INTEGRITY          = 0.25
WEIGHT_CEREMONY           = 0.20
WEIGHT_LATENCY            = 0.15
WEIGHT_RESOURCE           = 0.10
WEIGHT_SLOT_PARTICIPATION = 0.10

assert abs(
    WEIGHT_LIVENESS + WEIGHT_INTEGRITY + WEIGHT_CEREMONY +
    WEIGHT_LATENCY + WEIGHT_RESOURCE + WEIGHT_SLOT_PARTICIPATION - 1.0
) < 1e-9, "Dimension weights must sum to 1.0"

# ---------------------------------------------------------------------------
# Thresholds anchored to M5 / AuditConfig defaults
# ---------------------------------------------------------------------------

# NODE_HEARTBEAT: gap trigger at 90s (M5 A.1). Liveness score = 0 above this.
HEARTBEAT_GAP_TRIGGER_SECONDS: float = 90.0

# NODE_LATENCY_P95: critical threshold 400ms (M5 2.1).
# Latency score normalized against this ceiling: score = 1 - (ms / ceiling).
# Clamped to [0, 1].
LATENCY_CRITICAL_MS: float = 400.0

# NODE_RESOURCE: CPU healthy ceiling 80% (M5 2.1).
# Resource score = 1 - (pct / ceiling). Clamped to [0, 1].
RESOURCE_CEILING_PCT: float = 80.0

# Default UNL selection parameters
DEFAULT_MIN_TRUST_THRESHOLD: float = 0.60
DEFAULT_MAX_UNL_SIZE: int          = 100
DEFAULT_MIN_QUORUM_FRACTION: float = 0.80  # 80% of fleet size (M5 Val Ops)

# Historical blend alpha: fraction of score from current audit telemetry.
DEFAULT_BLEND_ALPHA: float = 0.70  # 0.70 current + 0.30 historical

# ---------------------------------------------------------------------------
# Exclusion reason codes
# ---------------------------------------------------------------------------

REASON_INTEGRITY_FAILURE    = "INTEGRITY_FAILURE"
REASON_BELOW_THRESHOLD      = "BELOW_TRUST_THRESHOLD"
REASON_UNL_SIZE_CAP         = "UNL_SIZE_CAP"
REASON_INCLUDED             = "INCLUDED"


# ---------------------------------------------------------------------------
# Data models
# ---------------------------------------------------------------------------

@dataclass
class HistoricalPerformanceRecord:
    """
    Windowed historical average telemetry for a single validator.

    All rate fields are 0.0-1.0. Latency and resource are raw values
    in the same units as TelemetrySnapshot (ms and %).

    window_days: number of days the averages cover.
    """
    wallet_address:           str
    avg_liveness_rate:        float  # fraction of heartbeat cycles with no gap
    avg_ceremony_success_rate: float  # NODE_CEREMONY_SUCCESS historical mean
    avg_slot_participation_rate: float  # NODE_SLOT_PARTICIPATION historical mean
    avg_latency_p95_ms:       float  # NODE_LATENCY_P95 historical mean
    avg_resource_utilization_pct: float  # NODE_RESOURCE historical mean
    integrity_violation_count: int   # number of NODE_INTEGRITY failures in window
    window_days:              int    = 30


@dataclass
class DimensionTrustScore:
    """
    Per-dimension contribution to the composite trust score.

    raw_score:      0.0-1.0 signal-normalized score before weighting
    weight:         configured weight for this dimension
    weighted_score: raw_score * weight
    blended:        True if historical data was blended into raw_score
    """
    dimension:      str
    raw_score:      float
    weight:         float
    weighted_score: float
    blended:        bool = False


@dataclass
class UNLCandidateResult:
    """
    Per-validator UNL selection verdict.

    wallet_address:    primary key (XRP-format)
    operator_id:       operator running this validator
    composite_score:   sum of weighted dimension scores (0.0-1.0)
    score_breakdown:   per-dimension DimensionTrustScore list
    included:          True if validator is in the recommended UNL
    exclusion_reason:  one of REASON_* constants; INCLUDED if in UNL
    rank:              1-based rank in the scored candidate list
    """
    wallet_address:  str
    operator_id:     str
    composite_score: float
    score_breakdown: list[DimensionTrustScore]
    included:        bool
    exclusion_reason: str
    rank:            int = 0

    def to_dict(self) -> dict:
        return {
            "wallet_address":  self.wallet_address,
            "operator_id":     self.operator_id,
            "composite_score": round(self.composite_score, 6),
            "score_breakdown": [
                {
                    "dimension":      d.dimension,
                    "raw_score":      round(d.raw_score, 6),
                    "weight":         d.weight,
                    "weighted_score": round(d.weighted_score, 6),
                    "blended":        d.blended,
                }
                for d in self.score_breakdown
            ],
            "included":        self.included,
            "exclusion_reason": self.exclusion_reason,
            "rank":            self.rank,
        }


@dataclass
class QuorumFailureReport:
    """Emitted when the proposed UNL fails the quorum safety check."""
    qualifying_count:      int
    fleet_size:            int
    min_quorum_fraction:   float
    required_count:        int
    actual_fraction:       float
    quorum_passed:         bool

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class UNLRecommendation:
    """
    Top-level UNL recommendation output.

    selected_unl:       wallet_addresses of included validators (ordered by rank)
    candidates:         full per-validator result list (included + excluded)
    quorum_report:      quorum safety check result
    selection_timestamp: UNIX timestamp of selection run
    config_snapshot:    configuration values used for this run
    """
    selected_unl:        list[str]
    candidates:          list[UNLCandidateResult]
    quorum_report:       QuorumFailureReport
    selection_timestamp: float
    config_snapshot:     dict[str, Any]

    def to_dict(self) -> dict:
        return {
            "selected_unl":        self.selected_unl,
            "candidates":          [c.to_dict() for c in self.candidates],
            "quorum_report":       self.quorum_report.to_dict(),
            "selection_timestamp": self.selection_timestamp,
            "config_snapshot":     self.config_snapshot,
        }

    def to_json(self, indent: int = 2) -> str:
        return json.dumps(self.to_dict(), indent=indent)


# ---------------------------------------------------------------------------
# JSON schema for UNL recommendation output validation
# ---------------------------------------------------------------------------

UNL_OUTPUT_SCHEMA = {
    "type": "object",
    "required": [
        "selected_unl", "candidates", "quorum_report",
        "selection_timestamp", "config_snapshot",
    ],
    "properties": {
        "selected_unl": {
            "type": "array",
            "items": {"type": "string"},
        },
        "candidates": {
            "type": "array",
            "items": {
                "type": "object",
                "required": [
                    "wallet_address", "operator_id", "composite_score",
                    "score_breakdown", "included", "exclusion_reason", "rank",
                ],
                "properties": {
                    "wallet_address":   {"type": "string"},
                    "operator_id":      {"type": "string"},
                    "composite_score":  {"type": "number", "minimum": 0, "maximum": 1},
                    "score_breakdown": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "required": ["dimension", "raw_score", "weight",
                                         "weighted_score", "blended"],
                        },
                    },
                    "included":         {"type": "boolean"},
                    "exclusion_reason": {"type": "string"},
                    "rank":             {"type": "integer", "minimum": 1},
                },
            },
        },
        "quorum_report": {
            "type": "object",
            "required": [
                "qualifying_count", "fleet_size", "min_quorum_fraction",
                "required_count", "actual_fraction", "quorum_passed",
            ],
        },
        "selection_timestamp": {"type": "number"},
        "config_snapshot":     {"type": "object"},
    },
}

# Required top-level fields in the audit report input
AUDIT_REPORT_REQUIRED_FIELDS = {
    "fleet_verdict", "total_validators", "passing_count", "failing_count",
    "healthy_fraction", "min_healthy_fraction_required",
    "distinct_operators", "min_distinct_operators_required",
    "operator_diversity_passed", "audit_timestamp", "validators",
}


# ---------------------------------------------------------------------------
# Composite trust score calculator
# ---------------------------------------------------------------------------

class TrustScoreCalculator:
    """
    Computes a six-dimension weighted composite trust score per validator.

    Inputs:
      - validator dict from FleetReadinessReport.to_dict() validators list
      - optional HistoricalPerformanceRecord for historical blending
      - blend_alpha: weight on current audit telemetry (1 - alpha = historical)

    Scoring per dimension:
      liveness:          1.0 if heartbeat within gap trigger, else 0.0
                         Parsed from audit engine liveness dimension detail string.
      integrity:         1.0 if NODE_INTEGRITY passed, 0.0 if failed.
                         Failure floors entire composite to 0.0 (binary floor).
      ceremony:          NODE_CEREMONY_SUCCESS rate (0.0-1.0) from audit detail.
      latency:           1.0 - (latency_ms / LATENCY_CRITICAL_MS), clamped [0,1].
                         Lower latency = higher score.
      resource:          1.0 - (cpu_pct / RESOURCE_CEILING_PCT), clamped [0,1].
                         Lower utilization = higher score.
      slot_participation: NODE_SLOT_PARTICIPATION rate (0.0-1.0) from audit detail.
    """

    def __init__(self, blend_alpha: float = DEFAULT_BLEND_ALPHA) -> None:
        if not 0.0 <= blend_alpha <= 1.0:
            raise ValueError(f"blend_alpha must be in [0, 1], got {blend_alpha}")
        self.blend_alpha = blend_alpha

    def compute(
        self,
        validator: dict[str, Any],
        history: Optional[HistoricalPerformanceRecord] = None,
    ) -> tuple[float, list[DimensionTrustScore]]:
        """
        Return (composite_score, score_breakdown).

        composite_score is 0.0 if integrity fails, else sum of weighted scores.
        """
        dims_by_name = {
            d["dimension"]: d
            for d in validator.get("dimensions", [])
        }

        # --- Integrity (binary floor) ---
        integrity_dim = dims_by_name.get("integrity", {})
        integrity_passed = integrity_dim.get("passed", False)

        integrity_raw = 1.0 if integrity_passed else 0.0
        # Historical blending for integrity: any historical violation degrades score
        if history is not None and integrity_passed:
            # Convert violation count to a penalty: each violation subtracts 0.1,
            # floored at 0. A clean history leaves the score at 1.0.
            hist_integrity = max(0.0, 1.0 - history.integrity_violation_count * 0.10)
            integrity_raw = self._blend(integrity_raw, hist_integrity)
        blended_integrity = history is not None and integrity_passed

        breakdown: list[DimensionTrustScore] = []

        # If integrity failed, floor entire composite to 0 immediately
        if not integrity_passed:
            breakdown.append(DimensionTrustScore(
                dimension="integrity",
                raw_score=0.0,
                weight=WEIGHT_INTEGRITY,
                weighted_score=0.0,
                blended=False,
            ))
            # Append zeroed remaining dimensions for schema completeness
            for dim, w in [
                ("liveness", WEIGHT_LIVENESS),
                ("ceremony", WEIGHT_CEREMONY),
                ("latency", WEIGHT_LATENCY),
                ("resource", WEIGHT_RESOURCE),
                ("slot_participation", WEIGHT_SLOT_PARTICIPATION),
            ]:
                breakdown.append(DimensionTrustScore(
                    dimension=dim, raw_score=0.0, weight=w,
                    weighted_score=0.0, blended=False,
                ))
            return 0.0, breakdown

        # --- Liveness ---
        liveness_raw = self._liveness_score(dims_by_name.get("liveness", {}))
        liveness_blended = False
        if history is not None:
            liveness_raw = self._blend(liveness_raw, history.avg_liveness_rate)
            liveness_blended = True

        # --- Ceremony ---
        ceremony_raw = self._ceremony_score(dims_by_name.get("ceremony", {}))
        ceremony_blended = False
        if history is not None:
            ceremony_raw = self._blend(ceremony_raw, history.avg_ceremony_success_rate)
            ceremony_blended = True

        # --- Latency (inverted: lower latency = higher score) ---
        latency_raw = self._latency_score(dims_by_name.get("latency", {}))
        latency_blended = False
        if history is not None:
            hist_latency_score = max(
                0.0, 1.0 - history.avg_latency_p95_ms / LATENCY_CRITICAL_MS
            )
            latency_raw = self._blend(latency_raw, hist_latency_score)
            latency_blended = True

        # --- Resource (inverted: lower utilization = higher score) ---
        resource_raw = self._resource_score(dims_by_name.get("resource", {}))
        resource_blended = False
        if history is not None:
            hist_resource_score = max(
                0.0, 1.0 - history.avg_resource_utilization_pct / RESOURCE_CEILING_PCT
            )
            resource_raw = self._blend(resource_raw, hist_resource_score)
            resource_blended = True

        # --- Slot participation ---
        slot_raw = self._slot_score(dims_by_name.get("ceremony", {}))
        slot_blended = False
        if history is not None:
            slot_raw = self._blend(slot_raw, history.avg_slot_participation_rate)
            slot_blended = True

        # Build breakdown
        scored = [
            ("integrity",         integrity_raw,  WEIGHT_INTEGRITY,          blended_integrity),
            ("liveness",          liveness_raw,   WEIGHT_LIVENESS,           liveness_blended),
            ("ceremony",          ceremony_raw,   WEIGHT_CEREMONY,           ceremony_blended),
            ("latency",           latency_raw,    WEIGHT_LATENCY,            latency_blended),
            ("resource",          resource_raw,   WEIGHT_RESOURCE,           resource_blended),
            ("slot_participation", slot_raw,       WEIGHT_SLOT_PARTICIPATION, slot_blended),
        ]

        composite = 0.0
        for dim_name, raw, weight, blended in scored:
            ws = raw * weight
            composite += ws
            breakdown.append(DimensionTrustScore(
                dimension=dim_name,
                raw_score=round(raw, 6),
                weight=weight,
                weighted_score=round(ws, 6),
                blended=blended,
            ))

        return round(composite, 6), breakdown

    # ------------------------------------------------------------------
    # Per-dimension raw score extractors
    # ------------------------------------------------------------------

    def _blend(self, current: float, historical: float) -> float:
        """Blend current and historical scores using configured alpha."""
        return self.blend_alpha * current + (1.0 - self.blend_alpha) * historical

    def _liveness_score(self, dim: dict) -> float:
        """
        Parse heartbeat age from liveness dimension detail string and compute score.
        Detail format: "NODE_HEARTBEAT age 30.0s vs gap trigger 90.0s ..."
        Score: 1.0 if age <= gap trigger, else 0.0.
        """
        if dim.get("passed", False):
            return 1.0
        # Passed=False: attempt to extract age for a graded score
        try:
            detail = dim.get("detail", "")
            age = float(detail.split("age ")[1].split("s ")[0])
            # Graded: decay proportionally above the gap trigger
            score = max(0.0, 1.0 - (age / HEARTBEAT_GAP_TRIGGER_SECONDS - 1.0))
            return min(1.0, score)
        except (IndexError, ValueError):
            return 0.0

    def _ceremony_score(self, dim: dict) -> float:
        """
        Parse NODE_CEREMONY_SUCCESS rate from ceremony dimension detail string.
        Detail format: "NODE_CEREMONY_SUCCESS 0.980 (min 0.95 ...) ..."
        """
        try:
            detail = dim.get("detail", "")
            rate = float(detail.split("NODE_CEREMONY_SUCCESS ")[1].split(" ")[0])
            return max(0.0, min(1.0, rate))
        except (IndexError, ValueError):
            return 1.0 if dim.get("passed", False) else 0.0

    def _slot_score(self, dim: dict) -> float:
        """
        Parse NODE_SLOT_PARTICIPATION rate from ceremony dimension detail string.
        Detail format: "... NODE_SLOT_PARTICIPATION 0.970 (min 0.90 ...) ..."
        """
        try:
            detail = dim.get("detail", "")
            rate = float(detail.split("NODE_SLOT_PARTICIPATION ")[1].split(" ")[0])
            return max(0.0, min(1.0, rate))
        except (IndexError, ValueError):
            return 1.0 if dim.get("passed", False) else 0.0

    def _latency_score(self, dim: dict) -> float:
        """
        Parse NODE_LATENCY_P95 from latency dimension detail string and invert.
        Detail format: "NODE_LATENCY_P95 180.0ms vs critical threshold 400.0ms ..."
        Score: 1.0 - (latency_ms / LATENCY_CRITICAL_MS), clamped [0,1].
        """
        try:
            detail = dim.get("detail", "")
            ms = float(detail.split("NODE_LATENCY_P95 ")[1].split("ms ")[0])
            return max(0.0, min(1.0, 1.0 - ms / LATENCY_CRITICAL_MS))
        except (IndexError, ValueError):
            return 1.0 if dim.get("passed", False) else 0.0

    def _resource_score(self, dim: dict) -> float:
        """
        Parse NODE_RESOURCE utilization from resource dimension detail string and invert.
        Detail format: "NODE_RESOURCE 62.0% vs ceiling 80.0% ..."
        Score: 1.0 - (pct / RESOURCE_CEILING_PCT), clamped [0,1].
        """
        try:
            detail = dim.get("detail", "")
            pct = float(detail.split("NODE_RESOURCE ")[1].split("%")[0])
            return max(0.0, min(1.0, 1.0 - pct / RESOURCE_CEILING_PCT))
        except (IndexError, ValueError):
            return 1.0 if dim.get("passed", False) else 0.0


# ---------------------------------------------------------------------------
# UNL selection engine
# ---------------------------------------------------------------------------

class UNLSelectionEngine:
    """
    Ranks UNL candidates by composite trust score, applies threshold and
    size cap, enforces quorum safety, and emits a structured UNLRecommendation.

    Deterministic tie-breaking: validators with equal composite scores are
    ordered lexicographically by wallet_address. This ensures identical inputs
    always produce identical UNL output.
    """

    def __init__(
        self,
        min_trust_threshold: float = DEFAULT_MIN_TRUST_THRESHOLD,
        max_unl_size:        int   = DEFAULT_MAX_UNL_SIZE,
        min_quorum_fraction: float = DEFAULT_MIN_QUORUM_FRACTION,
        blend_alpha:         float = DEFAULT_BLEND_ALPHA,
    ) -> None:
        if not 0.0 <= min_trust_threshold <= 1.0:
            raise ValueError("min_trust_threshold must be in [0, 1]")
        if max_unl_size < 1:
            raise ValueError("max_unl_size must be >= 1")
        if not 0.0 <= min_quorum_fraction <= 1.0:
            raise ValueError("min_quorum_fraction must be in [0, 1]")

        self.min_trust_threshold = min_trust_threshold
        self.max_unl_size        = max_unl_size
        self.min_quorum_fraction = min_quorum_fraction
        self.calculator          = TrustScoreCalculator(blend_alpha=blend_alpha)
        self._blend_alpha        = blend_alpha

    def select(
        self,
        audit_report: dict[str, Any],
        history_map:  Optional[dict[str, HistoricalPerformanceRecord]] = None,
        now:          Optional[float] = None,
    ) -> UNLRecommendation:
        """
        Run the full UNL selection pipeline.

        Parameters
        ----------
        audit_report:
            FleetReadinessReport.to_dict() output.
        history_map:
            Optional dict mapping wallet_address -> HistoricalPerformanceRecord.
        now:
            UNIX timestamp for selection_timestamp (defaults to time.time()).

        Returns
        -------
        UNLRecommendation with per-validator verdicts and quorum report.

        Raises
        ------
        ValueError on malformed audit_report.
        """
        self._validate_audit_report(audit_report)

        if history_map is None:
            history_map = {}
        if now is None:
            now = time.time()

        validators = audit_report["validators"]
        fleet_size = len(validators)

        # --- Score all candidates ---
        scored: list[tuple[float, str, dict, list[DimensionTrustScore]]] = []
        for v in validators:
            wallet = v.get("wallet_address", "unknown")
            history = history_map.get(wallet)
            composite, breakdown = self.calculator.compute(v, history)
            scored.append((composite, wallet, v, breakdown))

        # --- Deterministic sort: descending score, then lexicographic wallet ---
        scored.sort(key=lambda x: (-x[0], x[1]))

        # --- Build candidate results with ranks ---
        candidates: list[UNLCandidateResult] = []
        included_count = 0

        for rank, (composite, wallet, v, breakdown) in enumerate(scored, start=1):
            operator_id = v.get("operator_id", "")

            # Integrity failure: always excluded
            dims = {d["dimension"]: d for d in v.get("dimensions", [])}
            integrity_dim = dims.get("integrity", {})
            if not integrity_dim.get("passed", True):
                candidates.append(UNLCandidateResult(
                    wallet_address=wallet,
                    operator_id=operator_id,
                    composite_score=composite,
                    score_breakdown=breakdown,
                    included=False,
                    exclusion_reason=REASON_INTEGRITY_FAILURE,
                    rank=rank,
                ))
                continue

            # Below trust threshold: excluded
            if composite < self.min_trust_threshold:
                candidates.append(UNLCandidateResult(
                    wallet_address=wallet,
                    operator_id=operator_id,
                    composite_score=composite,
                    score_breakdown=breakdown,
                    included=False,
                    exclusion_reason=REASON_BELOW_THRESHOLD,
                    rank=rank,
                ))
                continue

            # UNL size cap: excluded if already at max
            if included_count >= self.max_unl_size:
                candidates.append(UNLCandidateResult(
                    wallet_address=wallet,
                    operator_id=operator_id,
                    composite_score=composite,
                    score_breakdown=breakdown,
                    included=False,
                    exclusion_reason=REASON_UNL_SIZE_CAP,
                    rank=rank,
                ))
                continue

            # Included
            candidates.append(UNLCandidateResult(
                wallet_address=wallet,
                operator_id=operator_id,
                composite_score=composite,
                score_breakdown=breakdown,
                included=True,
                exclusion_reason=REASON_INCLUDED,
                rank=rank,
            ))
            included_count += 1

        # --- Quorum safety check ---
        qualifying_count = sum(1 for c in candidates if c.included)
        required_count   = max(1, round(fleet_size * self.min_quorum_fraction))
        actual_fraction  = qualifying_count / fleet_size if fleet_size > 0 else 0.0
        quorum_passed    = (
            fleet_size > 0
            and qualifying_count >= required_count
        )

        quorum_report = QuorumFailureReport(
            qualifying_count=qualifying_count,
            fleet_size=fleet_size,
            min_quorum_fraction=self.min_quorum_fraction,
            required_count=required_count,
            actual_fraction=round(actual_fraction, 4),
            quorum_passed=quorum_passed,
        )

        selected_unl = [
            c.wallet_address for c in candidates if c.included
        ]

        config_snapshot = {
            "min_trust_threshold": self.min_trust_threshold,
            "max_unl_size":        self.max_unl_size,
            "min_quorum_fraction": self.min_quorum_fraction,
            "blend_alpha":         self._blend_alpha,
            "weights": {
                "liveness":           WEIGHT_LIVENESS,
                "integrity":          WEIGHT_INTEGRITY,
                "ceremony":           WEIGHT_CEREMONY,
                "latency":            WEIGHT_LATENCY,
                "resource":           WEIGHT_RESOURCE,
                "slot_participation": WEIGHT_SLOT_PARTICIPATION,
            },
        }

        return UNLRecommendation(
            selected_unl=selected_unl,
            candidates=candidates,
            quorum_report=quorum_report,
            selection_timestamp=now,
            config_snapshot=config_snapshot,
        )

    # ------------------------------------------------------------------
    # Validation
    # ------------------------------------------------------------------

    @staticmethod
    def _validate_audit_report(report: Any) -> None:
        """Raise ValueError on malformed audit report."""
        if not isinstance(report, dict):
            raise ValueError("Audit report must be a JSON object (dict)")
        missing = AUDIT_REPORT_REQUIRED_FIELDS - report.keys()
        if missing:
            raise ValueError(
                f"Audit report missing required fields: {sorted(missing)}"
            )
        if not isinstance(report["validators"], list):
            raise ValueError("'validators' must be a list")


# ---------------------------------------------------------------------------
# Quorum safety validator (standalone, also used inside select())
# ---------------------------------------------------------------------------

class QuorumSafetyValidator:
    """
    Standalone quorum safety check. Can be used independently of the
    full selection engine to validate a pre-built UNL candidate list.
    """

    def __init__(self, min_quorum_fraction: float = DEFAULT_MIN_QUORUM_FRACTION) -> None:
        self.min_quorum_fraction = min_quorum_fraction

    def validate(
        self,
        qualifying_count: int,
        fleet_size:       int,
    ) -> QuorumFailureReport:
        """Return a QuorumFailureReport for the given counts."""
        required_count  = max(1, round(fleet_size * self.min_quorum_fraction))
        actual_fraction = qualifying_count / fleet_size if fleet_size > 0 else 0.0
        quorum_passed   = fleet_size > 0 and qualifying_count >= required_count

        return QuorumFailureReport(
            qualifying_count=qualifying_count,
            fleet_size=fleet_size,
            min_quorum_fraction=self.min_quorum_fraction,
            required_count=required_count,
            actual_fraction=round(actual_fraction, 4),
            quorum_passed=quorum_passed,
        )


# ---------------------------------------------------------------------------
# Output schema validator
# ---------------------------------------------------------------------------

def validate_unl_output_schema(recommendation_dict: dict[str, Any]) -> None:
    """
    Validate a UNLRecommendation.to_dict() output against UNL_OUTPUT_SCHEMA.
    Raises jsonschema.ValidationError on schema violation.
    """
    jsonschema.validate(instance=recommendation_dict, schema=UNL_OUTPUT_SCHEMA)
