"""Stage 2 four-asset 5m offline training, calibration, and 3-way benchmark engine.

Supports BTC, ETH, SOL, and XRP 5m markets independently (zero cross-asset pooling).
Reads directional_checkpoint_observations in read-only mode, evaluates:
  - BASE_RATE
  - CLOB_IMPLIED_PROB (market mid implied probability from valuation_pricing)
  - BINARY_OPTION_NORMAL (analytical Phi(z) from binary_fair_prob_normal)
  - L2_LOGISTIC (standardized L2 logistic regression + dev-only Platt)
  - RESIDUAL_LOGISTIC_ON_PHI (logit(Phi(z)) base + L2 residual ML + dev-only Platt)
using true two-sided executable costs (including underdogs p < 0.50) and edge-filtered
replay PnL. Emits a self-verifying SHA-256 JSON research artifact without changing
PAPER/LIVE execution permissions.
"""

from __future__ import annotations

import hashlib
import json
import math
import random
import sqlite3
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

from direction_engine_v3.domain import Asset, Horizon
from direction_engine_v3.features import DIRECTIONAL_FEATURE_SCHEMA_V2

FIVE_MIN_ARTIFACT_SCHEMA_VERSION: Final = "FIVE_MIN_MODEL_ARTIFACT_V2"
FIVE_MIN_CHECKPOINT_TARGETS: Final = (120, 90, 60, 45, 30)
CORE_V2_FEATURES: Final = (
    "ptb_normalized_distance",
    "log_moneyness",
    "tte_fraction",
    "twap_lock_fraction",
    "short_return",
    "medium_return",
    "momentum",
    "realized_volatility",
    "volatility_acceleration",
    "trade_imbalance",
    "external_book_imbalance",
    "microprice_distance",
    "flip_rate",
    "regime_score",
)
OPTIONAL_V2_FEATURES: Final = (
    "official_ptb_distance",
    "spot_vs_twap_basis",
    "vol_scaled_distance",
    "binary_fair_prob_normal",
    "return_10s",
    "return_30s",
    "return_60s",
    "realized_vol_per_sqrt_sec",
    "trade_imbalance_30s",
    "book_imbalance_l5",
    "btc_lead_return_30s",
    "real_spot_perp_basis",
)
EXCLUDED_FEATURES: Final = ("spot_perp_basis", "signal_stability")
FORBIDDEN_FEATURE_TERMS: Final = ("polymarket", "clob", "contract_price")
REGULARIZATION_GRID: Final = (
    ("very_strong", 1.0),
    ("strong", 0.3),
    ("medium", 0.1),
    ("weak", 0.01),
)
DEFAULT_MIN_NET_EDGE: Final = 0.03
DEFAULT_UNCERTAINTY_BUFFER: Final = 0.01
DEFAULT_CHECKPOINT_TOLERANCE_SECONDS: Final = 12.0
MINIMUM_FINAL_HOLDOUT_CONDITIONS: Final = 30
MINIMUM_FOLD_VALIDATION_CONDITIONS: Final = 5
MINIMUM_PRICING_COVERAGE: Final = 0.30
MAXIMUM_ACCEPTABLE_ECE: Final = 0.08
MINIMUM_OPTIONAL_FEATURE_COVERAGE: Final = 0.80
BOOTSTRAP_RESAMPLES: Final = 500
MINIMUM_BOOTSTRAP_POSITIVE_EV_FRACTION: Final = 0.65
_NEAR_ZERO: Final = 1e-12
_PROB_EPS: Final = 1e-6


@dataclass(frozen=True, slots=True)
class TwoSidedValuation:
    up_all_in_cost: float | None
    down_all_in_cost: float | None
    implied_p_up_mid: float | None
    up_spread: float | None = None
    down_spread: float | None = None
    fee_formula_mode: str | None = None
    up_fill_fraction: float | None = None
    down_fill_fraction: float | None = None

    @property
    def both_sides_priced(self) -> bool:
        if (
            self.up_fill_fraction is None
            or not (1.0 - 1e-9 <= self.up_fill_fraction <= 1.0 + 1e-9)
        ):
            return False
        if (
            self.down_fill_fraction is None
            or not (1.0 - 1e-9 <= self.down_fill_fraction <= 1.0 + 1e-9)
        ):
            return False
        return (
            self.up_all_in_cost is not None
            and self.down_all_in_cost is not None
            and 0.0 < self.up_all_in_cost < 1.0
            and 0.0 < self.down_all_in_cost < 1.0
        )


@dataclass(frozen=True, slots=True)
class FiveMinExample:
    checkpoint_id: str
    condition_id: str
    asset: Asset
    target: int
    observed_at: datetime
    feature_map: dict[str, float]
    outcome_up: bool
    valuation: TwoSidedValuation


@dataclass(frozen=True, slots=True)
class FiveMinCondition:
    condition_id: str
    asset: Asset
    chronology: datetime
    outcome_up: bool
    examples_by_target: dict[int, FiveMinExample]


@dataclass(frozen=True, slots=True)
class FiveMinDataset:
    asset: Asset
    code_sha: str
    schema_version: str
    fingerprint: str
    conditions: tuple[FiveMinCondition, ...]
    excluded_rows: dict[str, int]
    leakage_violations: int
    label_conflicts: int
    checkpoint_counts: dict[int, int]
    earliest: str | None
    latest: str | None

    @property
    def unique_conditions(self) -> int:
        return len(self.conditions)

    @property
    def row_count(self) -> int:
        return sum(len(item.examples_by_target) for item in self.conditions)

    @property
    def up_count(self) -> int:
        return sum(1 for item in self.conditions if item.outcome_up)

    @property
    def down_count(self) -> int:
        return self.unique_conditions - self.up_count

    def as_dict(self) -> dict[str, object]:
        return {
            "asset": self.asset.value,
            "horizon": Horizon.FIVE_MINUTES.value,
            "code_sha": self.code_sha,
            "schema_version": self.schema_version,
            "fingerprint": self.fingerprint,
            "unique_conditions": self.unique_conditions,
            "row_count": self.row_count,
            "up_count": self.up_count,
            "down_count": self.down_count,
            "checkpoint_counts": {
                str(k): v for k, v in sorted(self.checkpoint_counts.items())
            },
            "excluded_rows": dict(self.excluded_rows),
            "leakage_violations": self.leakage_violations,
            "label_conflicts": self.label_conflicts,
            "earliest": self.earliest,
            "latest": self.latest,
        }


@dataclass(frozen=True, slots=True)
class TwoSidedMetrics:
    model_name: str
    conditions: int
    up: int
    down: int
    accuracy: float
    brier: float
    log_loss: float
    ece: float
    mean_probability: float
    empirical_up_rate: float
    brier_skill_vs_clob: float | None
    logloss_delta_vs_clob: float | None
    pricing_coverage: float
    trade_count: int
    trade_rate: float
    win_rate: float | None
    mean_expected_net_edge: float | None
    realized_after_cost_ev: float | None
    replay_pnl: float | None
    maximum_drawdown: float | None
    profit_factor: float | None
    matched_clob_count: int = 0
    excluded_from_clob_count: int = 0
    clob_coverage: float = 0.0
    matched_model_brier: float | None = None
    matched_model_log_loss: float | None = None
    matched_clob_brier: float | None = None
    matched_clob_log_loss: float | None = None

    def as_dict(self) -> dict[str, object]:
        return {
            "model_name": self.model_name,
            "conditions": self.conditions,
            "up": self.up,
            "down": self.down,
            "accuracy": self.accuracy,
            "brier": self.brier,
            "log_loss": self.log_loss,
            "ece": self.ece,
            "mean_probability": self.mean_probability,
            "empirical_up_rate": self.empirical_up_rate,
            "brier_skill_vs_clob": self.brier_skill_vs_clob,
            "logloss_delta_vs_clob": self.logloss_delta_vs_clob,
            "matched_clob_count": self.matched_clob_count,
            "excluded_from_clob_count": self.excluded_from_clob_count,
            "clob_coverage": self.clob_coverage,
            "matched_model_brier": self.matched_model_brier,
            "matched_model_log_loss": self.matched_model_log_loss,
            "matched_clob_brier": self.matched_clob_brier,
            "matched_clob_log_loss": self.matched_clob_log_loss,
            "pricing_coverage": self.pricing_coverage,
            "trade_count": self.trade_count,
            "trade_rate": self.trade_rate,
            "win_rate": self.win_rate,
            "mean_expected_net_edge": self.mean_expected_net_edge,
            "realized_after_cost_ev": self.realized_after_cost_ev,
            "replay_pnl": self.replay_pnl,
            "maximum_drawdown": self.maximum_drawdown,
            "profit_factor": self.profit_factor,
        }


@dataclass(frozen=True, slots=True)
class BootstrapUncertainty:
    status: str
    resamples: int
    trade_count: int
    realized_ev_p05: float | None
    realized_ev_p50: float | None
    realized_ev_p95: float | None
    replay_pnl_p05: float | None
    replay_pnl_p50: float | None
    replay_pnl_p95: float | None
    method: str = "circular_block_bootstrap"
    block_length: int = 1
    positive_ev_fraction: float | None = None
    seed: int | None = None

    def as_dict(self) -> dict[str, object]:
        return {
            "status": self.status,
            "method": self.method,
            "block_length": self.block_length,
            "resamples": self.resamples,
            "trade_count": self.trade_count,
            "realized_ev_p05": self.realized_ev_p05,
            "realized_ev_p50": self.realized_ev_p50,
            "realized_ev_p95": self.realized_ev_p95,
            "replay_pnl_p05": self.replay_pnl_p05,
            "replay_pnl_p50": self.replay_pnl_p50,
            "replay_pnl_p95": self.replay_pnl_p95,
            "positive_ev_fraction": self.positive_ev_fraction,
            "seed": self.seed,
        }


@dataclass(frozen=True, slots=True)
class _Scaler:
    means: tuple[float, ...]
    scales: tuple[float, ...]

    def transform_one(self, row: tuple[float, ...]) -> tuple[float, ...]:
        return tuple(
            (val - mean) / scale
            for val, mean, scale in zip(row, self.means, self.scales, strict=True)
        )

    def transform(self, rows: tuple[tuple[float, ...], ...]) -> tuple[tuple[float, ...], ...]:
        return tuple(self.transform_one(row) for row in rows)


@dataclass(frozen=True, slots=True)
class _LinearModel:
    model_family: str  # "L2_LOGISTIC" | "RESIDUAL_LOGISTIC_ON_PHI"
    feature_names: tuple[str, ...]
    coefficients: tuple[float, ...]
    intercept: float
    scaler: _Scaler
    phi_weight: float | None = None

    def score_from_map(self, feature_map: Mapping[str, float]) -> float | None:
        values: list[float] = []
        for name in self.feature_names:
            val = feature_map.get(name)
            if val is None or not math.isfinite(val):
                return None
            values.append(val)
        scaled = self.scaler.transform_one(tuple(values))
        linear = self.intercept + sum(
            coef * x for coef, x in zip(self.coefficients, scaled, strict=True)
        )
        if self.model_family == "RESIDUAL_LOGISTIC_ON_PHI":
            phi_prob = feature_map.get("binary_fair_prob_normal")
            if phi_prob is None or not math.isfinite(phi_prob) or self.phi_weight is None:
                return None
            linear += self.phi_weight * _logit(phi_prob)
        return linear

    def probability_from_map(self, feature_map: Mapping[str, float]) -> float | None:
        score = self.score_from_map(feature_map)
        return None if score is None else _sigmoid(score)


@dataclass(frozen=True, slots=True)
class _PlattCalibrator:
    coefficient: float
    intercept: float

    def calibrate_score(self, score: float) -> float:
        return _sigmoid(self.intercept + self.coefficient * score)


@dataclass(frozen=True, slots=True)
class FiveMinFoldSummary:
    fold: int
    checkpoint: int
    model_family: str
    regularization: str
    train_conditions: int
    validation_conditions: int
    challenger_brier: float
    challenger_log_loss: float
    base_brier: float
    base_log_loss: float
    clob_brier: float | None
    clob_log_loss: float | None
    challenger_matched_clob_brier: float | None = None
    challenger_matched_clob_log_loss: float | None = None
    matched_clob_count: int = 0
    excluded_from_clob_count: int = 0

    def as_dict(self) -> dict[str, object]:
        return {
            "fold": self.fold,
            "checkpoint": self.checkpoint,
            "model_family": self.model_family,
            "regularization": self.regularization,
            "train_conditions": self.train_conditions,
            "validation_conditions": self.validation_conditions,
            "challenger_brier": self.challenger_brier,
            "challenger_log_loss": self.challenger_log_loss,
            "base_brier": self.base_brier,
            "base_log_loss": self.base_log_loss,
            "clob_brier": self.clob_brier,
            "clob_log_loss": self.clob_log_loss,
            "challenger_matched_clob_brier": self.challenger_matched_clob_brier,
            "challenger_matched_clob_log_loss": self.challenger_matched_clob_log_loss,
            "matched_clob_count": self.matched_clob_count,
            "excluded_from_clob_count": self.excluded_from_clob_count,
        }


@dataclass(frozen=True, slots=True)
class FiveMinPrediction:
    status: str
    reason: str
    model_id: str
    raw_p_up: float | None = None
    calibrated_p_up: float | None = None


@dataclass(frozen=True, slots=True)
class FiveMinModelArtifact:
    status: str
    reason: str
    model_id: str
    asset: Asset
    horizon: Horizon
    artifact_checksum: str | None
    feature_schema_version: str
    selected_checkpoint: int | None
    model_family: str | None
    feature_names: tuple[str, ...]
    model: _LinearModel | None
    calibrator: _PlattCalibrator | None
    min_net_edge: float
    uncertainty_buffer: float
    payload: dict[str, object]

    @property
    def ready(self) -> bool:
        return self.status == "READY" and self.model is not None

    def predict_from_feature_map(self, feature_map: Mapping[str, float]) -> FiveMinPrediction:
        if not self.ready or self.model is None:
            return FiveMinPrediction("UNAVAILABLE", self.reason, self.model_id)
        score = self.model.score_from_map(feature_map)
        if score is None:
            return FiveMinPrediction(
                "MISSING_FEATURES", "REQUIRED_FEATURES_UNAVAILABLE", self.model_id
            )
        raw_p = _sigmoid(score)
        cal_p = self.calibrator.calibrate_score(score) if self.calibrator is not None else raw_p
        return FiveMinPrediction(
            status="READY",
            reason="FIVE_MIN_PREDICTION_READY",
            model_id=self.model_id,
            raw_p_up=raw_p,
            calibrated_p_up=cal_p,
        )


@dataclass(frozen=True, slots=True)
class FiveMinTrainingResult:
    asset: Asset
    verdict: str  # "GO" | "NO_GO" | "INSUFFICIENT_EVIDENCE"
    marker: str
    dataset: FiveMinDataset
    selected_checkpoint: int | None
    selected_model_family: str | None
    selected_regularization: str | None
    selected_feature_names: tuple[str, ...]
    development_folds: tuple[FiveMinFoldSummary, ...]
    benchmarks: dict[str, TwoSidedMetrics]
    winner_metrics: TwoSidedMetrics | None
    uncertainty: BootstrapUncertainty | None
    gate_table: tuple[dict[str, str], ...]
    failed_gates: tuple[str, ...]
    artifact_payload: dict[str, object] | None
    checkpoint_dev_diagnostics: tuple[dict[str, object], ...] = ()

    def as_dict(self) -> dict[str, object]:
        return {
            "asset": self.asset.value,
            "horizon": Horizon.FIVE_MINUTES.value,
            "verdict": self.verdict,
            "marker": self.marker,
            "dataset": self.dataset.as_dict(),
            "selected_checkpoint": self.selected_checkpoint,
            "selected_model_family": self.selected_model_family,
            "selected_regularization": self.selected_regularization,
            "selected_feature_names": list(self.selected_feature_names),
            "development_folds": [item.as_dict() for item in self.development_folds],
            "checkpoint_dev_diagnostics": list(self.checkpoint_dev_diagnostics),
            "benchmarks": {key: value.as_dict() for key, value in self.benchmarks.items()},
            "winner_metrics": (
                None if self.winner_metrics is None else self.winner_metrics.as_dict()
            ),
            "uncertainty": None if self.uncertainty is None else self.uncertainty.as_dict(),
            "gate_table": list(self.gate_table),
            "failed_gates": list(self.failed_gates),
            "artifact_checksum": (
                None
                if self.artifact_payload is None
                else self.artifact_payload.get("artifact_checksum")
            ),
            "artifact_status": "RESEARCH_ONLY",
            "execution_permission": "NONE",
            "real_order_submission": False,
        }


def load_5m_dataset(
    db_path: Path,
    *,
    asset: Asset,
    code_sha: str,
    schema_version: str = DIRECTIONAL_FEATURE_SCHEMA_V2,
    max_observed_at: datetime | None = None,
) -> FiveMinDataset:
    """Load an immutable, bucket-isolated 5m dataset from SQLite in read-only mode."""

    if max_observed_at is not None and max_observed_at.tzinfo is None:
        raise ValueError("max_observed_at must be timezone-aware")
    rows = _checkpoint_rows(db_path, asset=asset, max_observed_at=max_observed_at)
    excluded: dict[str, int] = {}
    leakage_violations = 0
    by_condition: dict[str, dict[str, Any]] = {}
    for row in rows:
        checkpoint_id = str(row["checkpoint_id"])
        condition_id = str(row["condition_id"])
        target = int(row["checkpoint_target_tte_seconds"])
        observed_at = _parse_datetime(str(row["observed_at"]))
        if str(row["feature_schema_version"]) != schema_version:
            _increment(excluded, "FEATURE_SCHEMA_MISMATCH")
            continue
        if target not in FIVE_MIN_CHECKPOINT_TARGETS:
            _increment(excluded, "UNSUPPORTED_CHECKPOINT")
            continue
        payload = _json_object(str(row["payload_json"]))
        outcome = _json_object(str(row["outcome_json"]))
        if outcome.get("settlement_source_kind") != "OFFICIAL":
            _increment(excluded, "NON_OFFICIAL_OUTCOME")
            continue
        outcome_up = outcome.get("outcome_up")
        if not isinstance(outcome_up, bool):
            _increment(excluded, "OUTCOME_MISSING")
            continue
        resolved_at = _optional_datetime(outcome.get("official_resolved_at"))
        if resolved_at is not None and resolved_at <= observed_at:
            leakage_violations += 1
            _increment(excluded, "OFFICIAL_OUTCOME_NOT_AFTER_OBSERVATION")
            continue
        feature_vector = payload.get("feature_vector")
        if not isinstance(feature_vector, dict):
            _increment(excluded, "FEATURE_VECTOR_MISSING")
            continue
        if feature_vector.get("feature_set_version") != schema_version:
            _increment(excluded, "FEATURE_SET_MISMATCH")
            continue
        generated_at = _optional_datetime(feature_vector.get("generated_at"))
        if generated_at is not None and generated_at > observed_at:
            leakage_violations += 1
            _increment(excluded, "FEATURE_GENERATED_AFTER_OBSERVATION")
            continue
        raw_features = _feature_map_with_ts(feature_vector.get("features"))
        clean_features: dict[str, float] = {}
        bad_reason: str | None = None
        for name, (val, src_ts) in raw_features.items():
            lowered = name.lower()
            if any(term in lowered for term in FORBIDDEN_FEATURE_TERMS):
                leakage_violations += 1
                bad_reason = f"FORBIDDEN_CLOB_FEATURE:{name}"
                break
            if src_ts is not None and src_ts > observed_at:
                leakage_violations += 1
                bad_reason = f"FUTURE_SOURCE_TS:{name}"
                break
            if name not in EXCLUDED_FEATURES:
                clean_features[name] = val
        if bad_reason is not None:
            _increment(excluded, bad_reason)
            continue
        missing_core = next((n for n in CORE_V2_FEATURES if n not in clean_features), None)
        if missing_core is not None:
            _increment(excluded, f"MISSING_CORE_FEATURE:{missing_core}")
            continue
        valuation = _extract_two_sided_valuation(payload)
        state = by_condition.setdefault(
            condition_id,
            {
                "condition_id": condition_id,
                "chronology": observed_at,
                "outcome_up": outcome_up,
                "examples_by_target": {},
                "label_conflict": False,
            },
        )
        if bool(state["outcome_up"]) != outcome_up:
            state["label_conflict"] = True
            continue
        state["chronology"] = min(state["chronology"], observed_at)
        state["examples_by_target"][target] = FiveMinExample(
            checkpoint_id=checkpoint_id,
            condition_id=condition_id,
            asset=asset,
            target=target,
            observed_at=observed_at,
            feature_map=clean_features,
            outcome_up=outcome_up,
            valuation=valuation,
        )

    label_conflicts = sum(1 for item in by_condition.values() if bool(item["label_conflict"]))
    conditions = tuple(
        sorted(
            (
                FiveMinCondition(
                    condition_id=str(item["condition_id"]),
                    asset=asset,
                    chronology=item["chronology"],
                    outcome_up=bool(item["outcome_up"]),
                    examples_by_target=dict(item["examples_by_target"]),
                )
                for item in by_condition.values()
                if not bool(item["label_conflict"]) and item["examples_by_target"]
            ),
            key=lambda item: (item.chronology, item.condition_id),
        )
    )
    checkpoint_counts = {
        target: sum(1 for item in conditions if target in item.examples_by_target)
        for target in FIVE_MIN_CHECKPOINT_TARGETS
    }
    earliest = None if not conditions else conditions[0].chronology.isoformat()
    latest = None if not conditions else conditions[-1].chronology.isoformat()
    return FiveMinDataset(
        asset=asset,
        code_sha=code_sha,
        schema_version=schema_version,
        fingerprint=_dataset_fingerprint(asset, code_sha, schema_version, conditions),
        conditions=conditions,
        excluded_rows=excluded,
        leakage_violations=leakage_violations,
        label_conflicts=label_conflicts,
        checkpoint_counts=checkpoint_counts,
        earliest=earliest,
        latest=latest,
    )


def evaluate_two_sided(
    model_name: str,
    examples: tuple[FiveMinExample, ...],
    probabilities: tuple[float, ...],
    *,
    min_net_edge: float = DEFAULT_MIN_NET_EDGE,
    uncertainty_buffer: float = DEFAULT_UNCERTAINTY_BUFFER,
    clob_brier: float | None = None,
    clob_log_loss: float | None = None,
) -> TwoSidedMetrics:
    """Evaluate calibration, matched-subset CLOB skill, and two-sided edge-filtered PnL."""

    del clob_brier, clob_log_loss  # Always compute matched skill on exact paired examples (F11).
    if not examples or len(examples) != len(probabilities):
        raise ValueError("examples and probabilities must be non-empty and equal length")
    labels = tuple(1.0 if ex.outcome_up else 0.0 for ex in examples)
    brier = sum((p - y) ** 2 for p, y in zip(probabilities, labels, strict=True)) / len(examples)
    log_loss = sum(
        _log_loss(p, y) for p, y in zip(probabilities, labels, strict=True)
    ) / len(examples)
    accuracy = sum(
        1 for p, ex in zip(probabilities, examples, strict=True) if (p >= 0.5) is ex.outcome_up
    ) / len(examples)
    ece = _ece(probabilities, labels)

    # F11: Exact matched-subset comparison on identical (condition_id, target, observed_at) rows.
    matched_model_brier_sum = 0.0
    matched_model_ll_sum = 0.0
    matched_clob_brier_sum = 0.0
    matched_clob_ll_sum = 0.0
    matched_clob_count = 0
    for ex, p_up, y in zip(examples, probabilities, labels, strict=True):
        clob_p = ex.valuation.implied_p_up_mid
        if clob_p is not None and 0.0 < clob_p < 1.0:
            matched_clob_count += 1
            matched_model_brier_sum += (p_up - y) ** 2
            matched_model_ll_sum += _log_loss(p_up, y)
            matched_clob_brier_sum += (clob_p - y) ** 2
            matched_clob_ll_sum += _log_loss(clob_p, y)

    excluded_from_clob_count = len(examples) - matched_clob_count
    clob_coverage = matched_clob_count / len(examples)
    matched_model_brier: float | None = None
    matched_model_log_loss: float | None = None
    matched_clob_brier: float | None = None
    matched_clob_log_loss: float | None = None
    brier_skill: float | None = None
    logloss_delta: float | None = None
    if matched_clob_count > 0:
        mm_brier = matched_model_brier_sum / matched_clob_count
        mm_ll = matched_model_ll_sum / matched_clob_count
        mc_brier = matched_clob_brier_sum / matched_clob_count
        mc_ll = matched_clob_ll_sum / matched_clob_count
        matched_model_brier = mm_brier
        matched_model_log_loss = mm_ll
        matched_clob_brier = mc_brier
        matched_clob_log_loss = mc_ll
        brier_skill = 1.0 - (mm_brier / mc_brier) if mc_brier > _NEAR_ZERO else None
        logloss_delta = mm_ll - mc_ll

    priced_count = 0
    trade_pnls: list[float] = []
    expected_edges: list[float] = []
    wins = 0
    for ex, p_up in zip(examples, probabilities, strict=True):
        if not ex.valuation.both_sides_priced:
            continue
        assert ex.valuation.up_all_in_cost is not None
        assert ex.valuation.down_all_in_cost is not None
        priced_count += 1
        up_edge = p_up - ex.valuation.up_all_in_cost - uncertainty_buffer
        down_edge = (1.0 - p_up) - ex.valuation.down_all_in_cost - uncertainty_buffer
        if up_edge >= down_edge:
            best_up = True
            best_edge = up_edge
            cost = ex.valuation.up_all_in_cost
        else:
            best_up = False
            best_edge = down_edge
            cost = ex.valuation.down_all_in_cost
        if best_edge < min_net_edge:
            continue
        expected_edges.append(best_edge)
        won = ex.outcome_up is best_up
        if won:
            wins += 1
        trade_pnls.append((1.0 - cost) if won else -cost)

    trade_count = len(trade_pnls)
    gross_wins = sum(pnl for pnl in trade_pnls if pnl > 0.0)
    gross_losses = sum(-pnl for pnl in trade_pnls if pnl < 0.0)
    profit_factor: float | None = None
    if trade_count > 0:
        if gross_losses > _NEAR_ZERO:
            profit_factor = gross_wins / gross_losses
        elif gross_wins > _NEAR_ZERO:
            profit_factor = 999.0
        else:
            profit_factor = 0.0
    return TwoSidedMetrics(
        model_name=model_name,
        conditions=len(examples),
        up=sum(1 for ex in examples if ex.outcome_up),
        down=sum(1 for ex in examples if not ex.outcome_up),
        accuracy=accuracy,
        brier=brier,
        log_loss=log_loss,
        ece=ece,
        mean_probability=sum(probabilities) / len(probabilities),
        empirical_up_rate=sum(labels) / len(labels),
        brier_skill_vs_clob=brier_skill,
        logloss_delta_vs_clob=logloss_delta,
        pricing_coverage=priced_count / len(examples),
        trade_count=trade_count,
        trade_rate=(trade_count / priced_count) if priced_count else 0.0,
        win_rate=(wins / trade_count) if trade_count else None,
        mean_expected_net_edge=(sum(expected_edges) / trade_count) if trade_count else None,
        realized_after_cost_ev=(sum(trade_pnls) / trade_count) if trade_count else None,
        replay_pnl=sum(trade_pnls) if trade_count else None,
        maximum_drawdown=_maximum_drawdown(trade_pnls) if trade_count else None,
        profit_factor=profit_factor,
        matched_clob_count=matched_clob_count,
        excluded_from_clob_count=excluded_from_clob_count,
        clob_coverage=clob_coverage,
        matched_model_brier=matched_model_brier,
        matched_model_log_loss=matched_model_log_loss,
        matched_clob_brier=matched_clob_brier,
        matched_clob_log_loss=matched_clob_log_loss,
    )


def run_5m_training_pipeline(
    db_path: Path,
    *,
    asset: Asset,
    code_sha: str,
    schema_version: str = DIRECTIONAL_FEATURE_SCHEMA_V2,
    minimum_final_conditions: int = MINIMUM_FINAL_HOLDOUT_CONDITIONS,
    min_net_edge: float = DEFAULT_MIN_NET_EDGE,
    uncertainty_buffer: float = DEFAULT_UNCERTAINTY_BUFFER,
    checkpoint_targets: Sequence[int] = FIVE_MIN_CHECKPOINT_TARGETS,
) -> FiveMinTrainingResult:
    """Train, calibrate, and benchmark one 5m asset bucket against 3 baselines."""

    normalized_targets = tuple(dict.fromkeys(int(t) for t in checkpoint_targets))
    if not normalized_targets or any(
        t not in FIVE_MIN_CHECKPOINT_TARGETS for t in normalized_targets
    ):
        raise ValueError(
            f"checkpoint_targets must be a non-empty subset of {FIVE_MIN_CHECKPOINT_TARGETS}"
        )

    dataset = load_5m_dataset(
        db_path, asset=asset, code_sha=code_sha, schema_version=schema_version
    )
    prefix = f"FIVE_MIN_{asset.value}"
    if dataset.unique_conditions == 0:
        return _insufficient(dataset, f"{prefix}_INSUFFICIENT_EVIDENCE", "NO_LABELED_CONDITIONS")
    if dataset.leakage_violations or dataset.label_conflicts:
        return _no_go(dataset, f"{prefix}_NO_GO", ("DATA_INTEGRITY_BLOCKED",))
    if dataset.up_count == 0 or dataset.down_count == 0:
        return _insufficient(dataset, f"{prefix}_INSUFFICIENT_EVIDENCE", "SINGLE_CLASS_DATASET")

    dev, final = _chronological_holdout(dataset.conditions)
    final_up = sum(1 for item in final if item.outcome_up)
    final_down = len(final) - final_up
    if len(final) < minimum_final_conditions or final_up == 0 or final_down == 0:
        return _insufficient(
            dataset, f"{prefix}_INSUFFICIENT_EVIDENCE", "FINAL_HOLDOUT_NOT_ADEQUATE"
        )

    all_folds: list[FiveMinFoldSummary] = []
    # Tradeable candidates ranked strictly on dev walk-forward matched CLOB-relative deltas:
    # (matched_ll_delta, matched_br_delta, avg_ll, avg_br, -target, target, family, reg, pen)
    tradeable_candidates: list[tuple[float, float, float, float, int, int, str, str, float]] = []
    # Fallback candidates for unpriced synthetic datasets (fail-closed in final holdout gates):
    # (avg_log_loss, avg_brier, checkpoint, model_family, reg_name, penalty)
    fallback_candidates: list[tuple[float, float, int, str, str, float]] = []
    checkpoint_diagnostics: list[dict[str, object]] = []

    for target in normalized_targets:
        target_dev = tuple(c for c in dev if target in c.examples_by_target)
        dev_examples = tuple(c.examples_by_target[target] for c in target_dev)
        dev_count = len(dev_examples)
        dev_pricing_coverage = (
            sum(1 for ex in dev_examples if ex.valuation.both_sides_priced) / dev_count
            if dev_count
            else 0.0
        )
        dev_clob_coverage = (
            sum(
                1
                for ex in dev_examples
                if ex.valuation.implied_p_up_mid is not None
                and 0.0 < ex.valuation.implied_p_up_mid < 1.0
            )
            / dev_count
            if dev_count
            else 0.0
        )
        dev_tradeable = (
            dev_pricing_coverage >= MINIMUM_PRICING_COVERAGE
            and dev_clob_coverage >= MINIMUM_PRICING_COVERAGE
        )

        folds = _walk_forward_folds(target_dev)
        best_raw_ll: float | None = None
        best_matched_ll_delta: float | None = None
        best_matched_br_delta: float | None = None
        best_matched_family: str | None = None
        best_matched_reg: str | None = None
        matched_candidate_found = False

        if folds:
            for family in ("L2_LOGISTIC", "RESIDUAL_LOGISTIC_ON_PHI"):
                for reg_name, penalty in REGULARIZATION_GRID:
                    family_folds: list[FiveMinFoldSummary] = []
                    for idx, (train_c, val_c) in enumerate(folds, start=1):
                        # F12: Select features strictly inside each fold's training split.
                        train_examples = tuple(
                            c.examples_by_target[target]
                            for c in train_c
                            if target in c.examples_by_target
                        )
                        if family == "RESIDUAL_LOGISTIC_ON_PHI" and not _phi_available(
                            train_examples
                        ):
                            continue
                        fold_features = _select_dev_feature_names(train_examples)
                        fold_summary = _evaluate_fold(
                            idx,
                            target,
                            family,
                            reg_name,
                            penalty,
                            fold_features,
                            train_c,
                            val_c,
                        )
                        if fold_summary is not None:
                            family_folds.append(fold_summary)
                            all_folds.append(fold_summary)
                    if family_folds:
                        avg_ll = sum(f.challenger_log_loss for f in family_folds) / len(
                            family_folds
                        )
                        avg_br = sum(f.challenger_brier for f in family_folds) / len(family_folds)
                        if best_raw_ll is None or avg_ll < best_raw_ll:
                            best_raw_ll = avg_ll
                        fallback_candidates.append(
                            (avg_ll, avg_br, target, family, reg_name, penalty)
                        )
                        matched_folds = tuple(
                            f
                            for f in family_folds
                            if f.matched_clob_count > 0
                            and f.challenger_matched_clob_log_loss is not None
                            and f.clob_log_loss is not None
                            and f.challenger_matched_clob_brier is not None
                            and f.clob_brier is not None
                        )
                        if matched_folds:
                            matched_candidate_found = True
                            avg_matched_ll_delta = sum(
                                f.challenger_matched_clob_log_loss - f.clob_log_loss
                                for f in matched_folds
                                if f.challenger_matched_clob_log_loss is not None
                                and f.clob_log_loss is not None
                            ) / len(matched_folds)
                            avg_matched_br_delta = sum(
                                f.challenger_matched_clob_brier - f.clob_brier
                                for f in matched_folds
                                if f.challenger_matched_clob_brier is not None
                                and f.clob_brier is not None
                            ) / len(matched_folds)
                            if best_matched_ll_delta is None or (
                                avg_matched_ll_delta,
                                avg_matched_br_delta,
                            ) < (
                                best_matched_ll_delta,
                                (
                                    best_matched_br_delta
                                    if best_matched_br_delta is not None
                                    else float("inf")
                                ),
                            ):
                                best_matched_ll_delta = avg_matched_ll_delta
                                best_matched_br_delta = avg_matched_br_delta
                                best_matched_family = family
                                best_matched_reg = reg_name
                            if dev_tradeable:
                                tradeable_candidates.append(
                                    (
                                        avg_matched_ll_delta,
                                        avg_matched_br_delta,
                                        avg_ll,
                                        avg_br,
                                        -target,
                                        target,
                                        family,
                                        reg_name,
                                        penalty,
                                    )
                                )

        if not folds:
            eligibility_reason = "INSUFFICIENT_DEV_FOLDS"
        elif not dev_tradeable:
            eligibility_reason = "BELOW_MIN_DEV_COVERAGE"
        elif not matched_candidate_found:
            eligibility_reason = "NO_MATCHED_CLOB_FOLDS"
        else:
            eligibility_reason = "ELIGIBLE"

        checkpoint_diagnostics.append(
            {
                "checkpoint": target,
                "dev_conditions": dev_count,
                "dev_pricing_coverage": dev_pricing_coverage,
                "dev_clob_coverage": dev_clob_coverage,
                "eligible": eligibility_reason == "ELIGIBLE",
                "eligibility_reason": eligibility_reason,
                "best_dev_matched_ll_delta_vs_clob": best_matched_ll_delta,
                "best_dev_matched_brier_delta_vs_clob": best_matched_br_delta,
                "best_dev_avg_log_loss": best_raw_ll,
                "best_dev_model_family": best_matched_family,
                "best_dev_regularization": best_matched_reg,
            }
        )

    if not tradeable_candidates and not fallback_candidates:
        return _insufficient(
            dataset, f"{prefix}_INSUFFICIENT_EVIDENCE", "DEVELOPMENT_WALK_FORWARD_INSUFFICIENT"
        )

    if tradeable_candidates:
        tradeable_candidates.sort(
            key=lambda item: (
                item[0],
                item[1],
                item[2],
                item[3],
                item[4],
                item[6],
                item[7],
            )
        )
        _, _, _, _, _, sel_target, sel_family, sel_reg_name, sel_penalty = tradeable_candidates[0]
    else:
        fallback_candidates.sort(key=lambda item: (item[0], item[1], item[2], item[3], item[4]))
        _, _, sel_target, sel_family, sel_reg_name, sel_penalty = fallback_candidates[0]
    dev_target_examples = tuple(
        c.examples_by_target[sel_target] for c in dev if sel_target in c.examples_by_target
    )
    final_target_examples = tuple(
        c.examples_by_target[sel_target] for c in final if sel_target in c.examples_by_target
    )
    if not dev_target_examples or not final_target_examples:
        return _insufficient(
            dataset, f"{prefix}_INSUFFICIENT_EVIDENCE", "FINAL_CHECKPOINT_EMPTY"
        )

    selected_features = _select_dev_feature_names(dev_target_examples)
    # F12: Keep final rows with all selected features, and enforce minimum_final_conditions
    # AFTER checkpoint + feature filtering on unique independent condition_ids + both classes.
    eval_examples = tuple(
        ex for ex in final_target_examples if all(n in ex.feature_map for n in selected_features)
    )
    eval_condition_ids = {ex.condition_id for ex in eval_examples}
    eval_up = sum(1 for ex in eval_examples if ex.outcome_up)
    eval_down = len(eval_examples) - eval_up
    if len(eval_condition_ids) < minimum_final_conditions or eval_up == 0 or eval_down == 0:
        return _insufficient(
            dataset, f"{prefix}_INSUFFICIENT_EVIDENCE", "FINAL_CHECKPOINT_HOLDOUT_INSUFFICIENT"
        )

    # Fit both ML families on dev for transparent side-by-side holdout benchmarking.
    l2_model, l2_cal = _fit_family_with_platt(
        dev, sel_target, "L2_LOGISTIC", sel_penalty, selected_features
    )
    res_model: _LinearModel | None = None
    res_cal: _PlattCalibrator | None = None
    if _phi_available(dev_target_examples):
        res_model, res_cal = _fit_family_with_platt(
            dev, sel_target, "RESIDUAL_LOGISTIC_ON_PHI", sel_penalty, selected_features
        )

    winner_model = res_model if sel_family == "RESIDUAL_LOGISTIC_ON_PHI" else l2_model
    winner_cal = res_cal if sel_family == "RESIDUAL_LOGISTIC_ON_PHI" else l2_cal
    if winner_model is None:
        return _insufficient(dataset, f"{prefix}_INSUFFICIENT_EVIDENCE", "FINAL_MODEL_FIT_FAILED")

    # Compute CLOB implied benchmark on its exact matched subset.
    clob_pairs = tuple(
        (ex, ex.valuation.implied_p_up_mid)
        for ex in eval_examples
        if ex.valuation.implied_p_up_mid is not None
        and 0.0 < ex.valuation.implied_p_up_mid < 1.0
    )
    benchmarks: dict[str, TwoSidedMetrics] = {}
    clob_coverage = len(clob_pairs) / len(eval_examples)
    if clob_pairs:
        clob_ex = tuple(item[0] for item in clob_pairs)
        clob_probs = tuple(item[1] for item in clob_pairs)
        benchmarks["CLOB_IMPLIED_PROB"] = evaluate_two_sided(
            "CLOB_IMPLIED_PROB",
            clob_ex,
            clob_probs,
            min_net_edge=min_net_edge,
            uncertainty_buffer=uncertainty_buffer,
        )

    base_p = sum(1 for ex in dev_target_examples if ex.outcome_up) / len(dev_target_examples)
    base_metrics = evaluate_two_sided(
        "BASE_RATE",
        eval_examples,
        tuple(base_p for _ in eval_examples),
        min_net_edge=min_net_edge,
        uncertainty_buffer=uncertainty_buffer,
    )
    benchmarks["BASE_RATE"] = base_metrics

    phi_pairs = tuple(
        (ex, ex.feature_map["binary_fair_prob_normal"])
        for ex in eval_examples
        if "binary_fair_prob_normal" in ex.feature_map
    )
    if phi_pairs:
        benchmarks["BINARY_OPTION_NORMAL"] = evaluate_two_sided(
            "BINARY_OPTION_NORMAL",
            tuple(item[0] for item in phi_pairs),
            tuple(item[1] for item in phi_pairs),
            min_net_edge=min_net_edge,
            uncertainty_buffer=uncertainty_buffer,
        )

    if l2_model is not None:
        l2_probs = _predict_batch(l2_model, l2_cal, eval_examples)
        if l2_probs is not None:
            benchmarks["L2_LOGISTIC"] = evaluate_two_sided(
                "L2_LOGISTIC",
                eval_examples,
                l2_probs,
                min_net_edge=min_net_edge,
                uncertainty_buffer=uncertainty_buffer,
            )

    if res_model is not None:
        res_probs = _predict_batch(res_model, res_cal, eval_examples)
        if res_probs is not None:
            benchmarks["RESIDUAL_LOGISTIC_ON_PHI"] = evaluate_two_sided(
                "RESIDUAL_LOGISTIC_ON_PHI",
                eval_examples,
                res_probs,
                min_net_edge=min_net_edge,
                uncertainty_buffer=uncertainty_buffer,
            )

    winner_metrics = benchmarks.get(sel_family)
    winner_probs = _predict_batch(winner_model, winner_cal, eval_examples)
    if winner_metrics is None or winner_probs is None:
        return _insufficient(dataset, f"{prefix}_INSUFFICIENT_EVIDENCE", "WINNER_EVAL_FAILED")

    uncertainty = _bootstrap_trade_uncertainty(
        eval_examples,
        winner_probs,
        min_net_edge=min_net_edge,
        uncertainty_buffer=uncertainty_buffer,
    )
    winner_folds = tuple(
        f
        for f in all_folds
        if f.checkpoint == sel_target
        and f.model_family == sel_family
        and f.regularization == sel_reg_name
    )
    failed_gates, gate_table = _evaluate_go_gates(
        winner=winner_metrics,
        base=base_metrics,
        clob=benchmarks.get("CLOB_IMPLIED_PROB"),
        clob_coverage=clob_coverage,
        folds=winner_folds,
        uncertainty=uncertainty,
    )
    insufficient_codes = {
        "INSUFFICIENT_ECONOMIC_PRICING_COVERAGE",
        "INSUFFICIENT_CLOB_BENCHMARK_COVERAGE",
        "BOOTSTRAP_UNCERTAINTY_INSUFFICIENT_TRADES",
    }
    if any(code in insufficient_codes for code in failed_gates):
        verdict = "INSUFFICIENT_EVIDENCE"
        marker = f"{prefix}_INSUFFICIENT_EVIDENCE"
    elif failed_gates:
        verdict = "NO_GO"
        marker = f"{prefix}_NO_GO"
    else:
        verdict = "GO"
        marker = f"{prefix}_GO"

    artifact_payload = _build_artifact_payload(
        asset=asset,
        dataset=dataset,
        selected_checkpoint=sel_target,
        selected_regularization=sel_reg_name,
        l2_penalty=sel_penalty,
        model=winner_model,
        calibrator=winner_cal,
        min_net_edge=min_net_edge,
        uncertainty_buffer=uncertainty_buffer,
        benchmarks=benchmarks,
        uncertainty=uncertainty,
        gate_table=gate_table,
        failed_gates=failed_gates,
        verdict=verdict,
        marker=marker,
    )
    return FiveMinTrainingResult(
        asset=asset,
        verdict=verdict,
        marker=marker,
        dataset=dataset,
        selected_checkpoint=sel_target,
        selected_model_family=sel_family,
        selected_regularization=sel_reg_name,
        selected_feature_names=winner_model.feature_names,
        development_folds=tuple(all_folds),
        benchmarks=benchmarks,
        winner_metrics=winner_metrics,
        uncertainty=uncertainty,
        gate_table=gate_table,
        failed_gates=failed_gates,
        artifact_payload=artifact_payload,
        checkpoint_dev_diagnostics=tuple(checkpoint_diagnostics),
    )


def load_5m_model_artifact(path: Path) -> FiveMinModelArtifact:
    """Load and SHA-256 verify a persisted FIVE_MIN_MODEL_ARTIFACT_V2 file."""

    fallback_asset = Asset.SOL
    if not path.exists():
        return _unavailable_artifact("ARTIFACT_MISSING", fallback_asset, str(path))
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return _unavailable_artifact(
            f"ARTIFACT_UNREADABLE:{type(exc).__name__}", fallback_asset, str(path)
        )
    if not isinstance(raw, dict):
        return _unavailable_artifact("ARTIFACT_NOT_OBJECT", fallback_asset, str(path))
    try:
        if raw.get("artifact_schema_version") != FIVE_MIN_ARTIFACT_SCHEMA_VERSION:
            raise ValueError("SCHEMA_VERSION_MISMATCH")
        asset = Asset(str(raw["asset"]))
        horizon = Horizon(str(raw["horizon"]))
        if horizon is not Horizon.FIVE_MINUTES:
            raise ValueError("HORIZON_MISMATCH")
        expected_checksum = _compute_artifact_checksum(raw)
        if raw.get("artifact_checksum") != expected_checksum:
            raise ValueError("ARTIFACT_CHECKSUM_MISMATCH")
        model_id = str(raw["model_id"])
        feature_schema_version = str(raw["feature_schema_version"])
        checkpoint = int(str(raw["selected_checkpoint"]))
        model_payload = _require_dict(raw, "model")
        model_family = str(model_payload["family"])
        if model_family not in {"L2_LOGISTIC", "RESIDUAL_LOGISTIC_ON_PHI"}:
            raise ValueError("UNSUPPORTED_MODEL_FAMILY")
        feature_names = tuple(str(item) for item in _require_list(model_payload, "feature_names"))
        for fname in feature_names:
            if any(term in fname.lower() for term in FORBIDDEN_FEATURE_TERMS):
                raise ValueError("FORBIDDEN_CLOB_FEATURE")
        scaler_payload = _require_dict(model_payload, "scaler")
        means = _float_tuple(scaler_payload, "means", len(feature_names))
        scales = _float_tuple(scaler_payload, "scales", len(feature_names))
        coefficients = _float_tuple(model_payload, "coefficients", len(feature_names))
        intercept = _finite_float(model_payload.get("intercept"))
        if intercept is None:
            raise ValueError("INVALID_INTERCEPT")
        phi_weight_raw = model_payload.get("phi_weight")
        phi_weight = None if phi_weight_raw is None else _finite_float(phi_weight_raw)
        if model_family == "RESIDUAL_LOGISTIC_ON_PHI" and phi_weight is None:
            raise ValueError("MISSING_PHI_WEIGHT")
        platt_payload = model_payload.get("platt_calibrator")
        calibrator: _PlattCalibrator | None = None
        if isinstance(platt_payload, dict):
            pc = _finite_float(platt_payload.get("coefficient"))
            pi = _finite_float(platt_payload.get("intercept"))
            if pc is not None and pi is not None:
                calibrator = _PlattCalibrator(pc, pi)
        policy = _require_dict(raw, "decision_policy")
        min_net_edge = _finite_float(policy.get("min_net_edge")) or DEFAULT_MIN_NET_EDGE
        uncertainty_buffer = (
            _finite_float(policy.get("uncertainty_buffer")) or DEFAULT_UNCERTAINTY_BUFFER
        )
    except (KeyError, TypeError, ValueError) as exc:
        return _unavailable_artifact(f"ARTIFACT_INVALID:{exc}", fallback_asset, str(path))

    model = _LinearModel(
        model_family=model_family,
        feature_names=feature_names,
        coefficients=coefficients,
        intercept=intercept,
        scaler=_Scaler(means=means, scales=scales),
        phi_weight=phi_weight,
    )
    return FiveMinModelArtifact(
        status="READY",
        reason="FIVE_MIN_ARTIFACT_READY",
        model_id=model_id,
        asset=asset,
        horizon=horizon,
        artifact_checksum=expected_checksum,
        feature_schema_version=feature_schema_version,
        selected_checkpoint=checkpoint,
        model_family=model_family,
        feature_names=feature_names,
        model=model,
        calibrator=calibrator,
        min_net_edge=min_net_edge,
        uncertainty_buffer=uncertainty_buffer,
        payload=dict(raw),
    )


def render_5m_benchmark_markdown(result: FiveMinTrainingResult) -> str:
    ds = result.dataset
    lines = [
        f"# {result.asset.value}-5m Offline Training & 3-Way Benchmark",
        "",
        f"- Verdict: **{result.verdict}** (`{result.marker}`)",
        f"- Schema: `{ds.schema_version}`",
        f"- Dataset Fingerprint: `{ds.fingerprint}`",
        f"- Unique Conditions: `{ds.unique_conditions}` (UP={ds.up_count} / DOWN={ds.down_count})",
        f"- Checkpoint Coverage: `{ds.checkpoint_counts}`",
        f"- Selected Checkpoint: `{result.selected_checkpoint}s` | "
        f"Family: `{result.selected_model_family}` | Reg: `{result.selected_regularization}`",
        f"- Leakage Violations: `{ds.leakage_violations}` | "
        f"Label Conflicts: `{ds.label_conflicts}`",
        "",
        "## Final Holdout 3-Way Benchmark Table",
        "",
        "| Model | Cond | Acc | Brier | LogLoss | ECE | Matched CLOB (Excl) | "
        "Matched Brier vs CLOB | Skill vs CLOB | Pricing Cov | Trades | WinRate | "
        "Realized EV | Replay PnL | MaxDD | PF |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    order = (
        "BASE_RATE",
        "CLOB_IMPLIED_PROB",
        "BINARY_OPTION_NORMAL",
        "L2_LOGISTIC",
        "RESIDUAL_LOGISTIC_ON_PHI",
    )
    for key in order:
        metrics = result.benchmarks.get(key)
        if metrics is None:
            continue
        matched_pair = (
            f"{metrics.matched_model_brier:.5f} / {metrics.matched_clob_brier:.5f}"
            if metrics.matched_model_brier is not None and metrics.matched_clob_brier is not None
            else "n/a"
        )
        lines.append(
            f"| {metrics.model_name} | {metrics.conditions} | {metrics.accuracy:.4f} | "
            f"{metrics.brier:.5f} | {metrics.log_loss:.5f} | {metrics.ece:.4f} | "
            f"{metrics.matched_clob_count} ({metrics.excluded_from_clob_count}) | "
            f"{matched_pair} | {_fmt_opt(metrics.brier_skill_vs_clob)} | "
            f"{metrics.pricing_coverage:.2%} | {metrics.trade_count} | "
            f"{_fmt_opt(metrics.win_rate)} | {_fmt_opt(metrics.realized_after_cost_ev)} | "
            f"{_fmt_opt(metrics.replay_pnl)} | {_fmt_opt(metrics.maximum_drawdown)} | "
            f"{_fmt_opt(metrics.profit_factor)} |"
        )
    if result.uncertainty is not None:
        unc = result.uncertainty
        lines.extend(
            [
                "",
                "## Bootstrap Uncertainty",
                "",
                f"- Method: `{unc.method}` (block_length=`{unc.block_length}`, "
                f"resamples=`{unc.resamples}`, trades=`{unc.trade_count}`)",
                f"- Realized EV (p05 / p50 / p95): `{_fmt_opt(unc.realized_ev_p05)}` / "
                f"`{_fmt_opt(unc.realized_ev_p50)}` / `{_fmt_opt(unc.realized_ev_p95)}`",
                f"- Positive EV Resample Fraction: `{_fmt_opt(unc.positive_ev_fraction)}`",
            ]
        )
    if result.checkpoint_dev_diagnostics:
        lines.extend(
            [
                "",
                "## Development Checkpoint Eligibility & Ranking",
                "",
                "| Checkpoint | Dev Cond | Dev Pricing Cov | Dev CLOB Cov | Eligible | Reason | "
                "Best Dev Matched LL Delta vs CLOB | Best Dev Avg LogLoss | Best Dev Candidate |",
                "|---|---:|---:|---:|---|---|---:|---:|---|",
            ]
        )
        for diag in result.checkpoint_dev_diagnostics:
            pricing_cov = _finite_float(diag.get("dev_pricing_coverage"))
            clob_cov = _finite_float(diag.get("dev_clob_coverage"))
            matched_ll_delta = _finite_float(diag.get("best_dev_matched_ll_delta_vs_clob"))
            avg_ll = _finite_float(diag.get("best_dev_avg_log_loss"))
            family = diag.get("best_dev_model_family")
            reg = diag.get("best_dev_regularization")
            candidate_label = f"{family} ({reg})" if family and reg else "n/a"
            pricing_str = f"{pricing_cov:.2%}" if pricing_cov is not None else "n/a"
            clob_str = f"{clob_cov:.2%}" if clob_cov is not None else "n/a"
            eligible_str = "YES" if bool(diag.get("eligible")) else "NO"
            lines.append(
                f"| {diag.get('checkpoint')}s | {diag.get('dev_conditions')} | "
                f"{pricing_str} | {clob_str} | {eligible_str} | "
                f"`{diag.get('eligibility_reason')}` | {_fmt_opt(matched_ll_delta)} | "
                f"{_fmt_opt(avg_ll)} | {candidate_label} |"
            )
    lines.extend(["", "## GO/NO-GO Gates", "", "| Gate | Result | Evidence |", "|---|---|---|"])
    for gate in result.gate_table:
        lines.append(f"| {gate['gate']} | {gate['result']} | {gate['evidence']} |")
    lines.extend(
        [
            "",
            "## Safety & Governance",
            "",
            "- Artifact status: `RESEARCH_ONLY`",
            "- `execution_permission`: `NONE`",
            "- `real_order_submission`: `false`",
        ]
    )
    return "\n".join(lines) + "\n"


def _select_dev_feature_names(examples: tuple[FiveMinExample, ...]) -> tuple[str, ...]:
    selected: list[str] = list(CORE_V2_FEATURES)
    total = len(examples)
    if total == 0:
        return tuple(selected)
    for name in OPTIONAL_V2_FEATURES:
        values = [ex.feature_map[name] for ex in examples if name in ex.feature_map]
        if len(values) / total < MINIMUM_OPTIONAL_FEATURE_COVERAGE:
            continue
        if len(values) >= 2 and min(values) != max(values):
            selected.append(name)
    return tuple(selected)


def _phi_available(examples: tuple[FiveMinExample, ...]) -> bool:
    if not examples:
        return False
    present = sum(1 for ex in examples if "binary_fair_prob_normal" in ex.feature_map)
    return (present / len(examples)) >= MINIMUM_OPTIONAL_FEATURE_COVERAGE


def _evaluate_fold(
    fold_index: int,
    target: int,
    model_family: str,
    reg_name: str,
    penalty: float,
    feature_names: tuple[str, ...],
    train_conditions: tuple[FiveMinCondition, ...],
    val_conditions: tuple[FiveMinCondition, ...],
) -> FiveMinFoldSummary | None:
    model, cal = _fit_family_with_platt(
        train_conditions, target, model_family, penalty, feature_names
    )
    if model is None:
        return None
    val_examples = tuple(
        c.examples_by_target[target]
        for c in val_conditions
        if target in c.examples_by_target
        and all(n in c.examples_by_target[target].feature_map for n in model.feature_names)
    )
    min_val_required = max(3, min(MINIMUM_FOLD_VALIDATION_CONDITIONS, len(val_conditions)))
    if len(val_examples) < min_val_required or not _both_classes(val_examples):
        return None
    probs = _predict_batch(model, cal, val_examples)
    if probs is None:
        return None
    train_ex = tuple(
        c.examples_by_target[target] for c in train_conditions if target in c.examples_by_target
    )
    if not train_ex:
        return None
    base_p = sum(1 for ex in train_ex if ex.outcome_up) / len(train_ex)
    labels = tuple(1.0 if ex.outcome_up else 0.0 for ex in val_examples)
    ch_brier = sum((p - y) ** 2 for p, y in zip(probs, labels, strict=True)) / len(labels)
    ch_ll = sum(_log_loss(p, y) for p, y in zip(probs, labels, strict=True)) / len(labels)
    base_brier = sum((base_p - y) ** 2 for y in labels) / len(labels)
    base_ll = sum(_log_loss(base_p, y) for y in labels) / len(labels)
    # F11: Matched-subset challenger vs CLOB metrics on identical validation examples.
    matched_triples = [
        (p_model, ex.valuation.implied_p_up_mid, y)
        for p_model, ex, y in zip(probs, val_examples, labels, strict=True)
        if ex.valuation.implied_p_up_mid is not None
        and 0.0 < ex.valuation.implied_p_up_mid < 1.0
    ]
    matched_count = len(matched_triples)
    clob_brier = (
        sum((p_clob - y) ** 2 for _, p_clob, y in matched_triples) / matched_count
        if matched_count
        else None
    )
    clob_ll = (
        sum(_log_loss(p_clob, y) for _, p_clob, y in matched_triples) / matched_count
        if matched_count
        else None
    )
    ch_matched_brier = (
        sum((p_model - y) ** 2 for p_model, _, y in matched_triples) / matched_count
        if matched_count
        else None
    )
    ch_matched_ll = (
        sum(_log_loss(p_model, y) for p_model, _, y in matched_triples) / matched_count
        if matched_count
        else None
    )
    return FiveMinFoldSummary(
        fold=fold_index,
        checkpoint=target,
        model_family=model_family,
        regularization=reg_name,
        train_conditions=len(train_conditions),
        validation_conditions=len(val_examples),
        challenger_brier=ch_brier,
        challenger_log_loss=ch_ll,
        base_brier=base_brier,
        base_log_loss=base_ll,
        clob_brier=clob_brier,
        clob_log_loss=clob_ll,
        challenger_matched_clob_brier=ch_matched_brier,
        challenger_matched_clob_log_loss=ch_matched_ll,
        matched_clob_count=matched_count,
        excluded_from_clob_count=len(val_examples) - matched_count,
    )


def _fit_family_with_platt(
    conditions: tuple[FiveMinCondition, ...],
    target: int,
    model_family: str,
    penalty: float,
    feature_names: tuple[str, ...],
) -> tuple[_LinearModel | None, _PlattCalibrator | None]:
    effective_features = (
        tuple(n for n in feature_names if n != "binary_fair_prob_normal")
        if model_family == "RESIDUAL_LOGISTIC_ON_PHI"
        else feature_names
    )
    usable = tuple(
        c
        for c in conditions
        if target in c.examples_by_target
        and all(n in c.examples_by_target[target].feature_map for n in effective_features)
        and (
            model_family != "RESIDUAL_LOGISTIC_ON_PHI"
            or "binary_fair_prob_normal" in c.examples_by_target[target].feature_map
        )
    )
    if len(usable) < 10:
        return None, None
    split = max(1, int(len(usable) * 0.8))
    if split >= len(usable):
        return None, None
    train_ex = tuple(c.examples_by_target[target] for c in usable[:split])
    cal_ex = tuple(c.examples_by_target[target] for c in usable[split:])
    if not _both_classes(train_ex) or not _both_classes(cal_ex):
        return None, None
    model = _fit_linear_model(train_ex, model_family, penalty, effective_features)
    if model is None:
        return None, None
    cal_scores: list[float] = []
    cal_labels: list[bool] = []
    for ex in cal_ex:
        score = model.score_from_map(ex.feature_map)
        if score is not None:
            cal_scores.append(score)
            cal_labels.append(ex.outcome_up)
    calibrator = _fit_platt(tuple(cal_scores), tuple(cal_labels))
    return model, calibrator


def _fit_linear_model(
    examples: tuple[FiveMinExample, ...],
    model_family: str,
    penalty: float,
    feature_names: tuple[str, ...],
) -> _LinearModel | None:
    if not examples or not _both_classes(examples):
        return None
    # Keep only features with non-zero variance on this training fold.
    active_names: list[str] = []
    for name in feature_names:
        vals = [ex.feature_map[name] for ex in examples]
        if min(vals) != max(vals):
            active_names.append(name)
    if not active_names:
        return None
    final_names = tuple(active_names)
    rows = tuple(tuple(ex.feature_map[n] for n in final_names) for ex in examples)
    labels = tuple(1.0 if ex.outcome_up else 0.0 for ex in examples)
    scaler = _fit_scaler(rows)
    if scaler is None:
        return None
    scaled = scaler.transform(rows)
    if model_family == "RESIDUAL_LOGISTIC_ON_PHI":
        phi_logits = tuple(
            _logit(ex.feature_map["binary_fair_prob_normal"]) for ex in examples
        )
        coefficients, intercept, phi_weight = _fit_l2_residual(scaled, phi_logits, labels, penalty)
        return _LinearModel(
            model_family=model_family,
            feature_names=final_names,
            coefficients=coefficients,
            intercept=intercept,
            scaler=scaler,
            phi_weight=phi_weight,
        )
    coefficients, intercept = _fit_l2(scaled, labels, penalty)
    if all(abs(c) <= _NEAR_ZERO for c in coefficients):
        return None
    return _LinearModel(
        model_family="L2_LOGISTIC",
        feature_names=final_names,
        coefficients=coefficients,
        intercept=intercept,
        scaler=scaler,
        phi_weight=None,
    )


def _fit_scaler(rows: tuple[tuple[float, ...], ...]) -> _Scaler | None:
    width = len(rows[0])
    means: list[float] = []
    scales: list[float] = []
    for index in range(width):
        vals = [row[index] for row in rows]
        mean = sum(vals) / len(vals)
        var = sum((v - mean) ** 2 for v in vals) / len(vals)
        scale = math.sqrt(var)
        if scale <= _NEAR_ZERO:
            return None
        means.append(mean)
        scales.append(scale)
    return _Scaler(tuple(means), tuple(scales))


def _fit_l2(
    rows: tuple[tuple[float, ...], ...],
    labels: tuple[float, ...],
    penalty: float,
    *,
    iterations: int = 500,
    learning_rate: float = 0.05,
) -> tuple[tuple[float, ...], float]:
    pos_rate = min(0.99, max(0.01, sum(labels) / len(labels)))
    intercept = math.log(pos_rate / (1.0 - pos_rate))
    coefs = [0.0] * len(rows[0])
    scale = 1.0 / len(rows)
    for _ in range(iterations):
        grads = [0.0] * len(coefs)
        int_grad = 0.0
        for row, label in zip(rows, labels, strict=True):
            linear = intercept + sum(c * x for c, x in zip(coefs, row, strict=True))
            err = _sigmoid(linear) - label
            int_grad += err
            for idx, val in enumerate(row):
                grads[idx] += err * val
        intercept -= learning_rate * int_grad * scale
        for idx, grad in enumerate(grads):
            coefs[idx] -= learning_rate * (grad * scale + penalty * coefs[idx])
    return tuple(coefs), intercept


def _fit_l2_residual(
    rows: tuple[tuple[float, ...], ...],
    phi_logits: tuple[float, ...],
    labels: tuple[float, ...],
    penalty: float,
    *,
    iterations: int = 500,
    learning_rate: float = 0.05,
) -> tuple[tuple[float, ...], float, float]:
    """Fit phi_weight * logit(Phi(z)) + intercept + w^T x_scaled with L2 penalty on w."""

    phi_weight = 1.0
    intercept = 0.0
    coefs = [0.0] * len(rows[0])
    scale = 1.0 / len(rows)
    for _ in range(iterations):
        grads = [0.0] * len(coefs)
        int_grad = 0.0
        phi_grad = 0.0
        for row, phi_l, label in zip(rows, phi_logits, labels, strict=True):
            linear = (
                phi_weight * phi_l
                + intercept
                + sum(c * x for c, x in zip(coefs, row, strict=True))
            )
            err = _sigmoid(linear) - label
            int_grad += err
            phi_grad += err * phi_l
            for idx, val in enumerate(row):
                grads[idx] += err * val
        intercept -= learning_rate * int_grad * scale
        # Regularize phi_weight softly toward 1.0 (analytical prior)
        phi_weight -= learning_rate * (phi_grad * scale + penalty * (phi_weight - 1.0))
        phi_weight = max(0.0, min(4.0, phi_weight))
        for idx, grad in enumerate(grads):
            coefs[idx] -= learning_rate * (grad * scale + penalty * coefs[idx])
    return tuple(coefs), intercept, phi_weight


def _fit_platt(scores: tuple[float, ...], labels: tuple[bool, ...]) -> _PlattCalibrator | None:
    if len(scores) < 10 or len(set(labels)) <= 1:
        return None
    n_pos = sum(1 for y in labels if y)
    n_neg = len(labels) - n_pos
    t_pos = (n_pos + 1.0) / (n_pos + 2.0)
    t_neg = 1.0 / (n_neg + 2.0)
    smoothed = tuple(t_pos if y else t_neg for y in labels)
    coef = 1.0
    intercept = 0.0
    inv_n = 1.0 / len(scores)
    for _ in range(300):
        grad_a = 0.0
        grad_b = 0.0
        for score, target in zip(scores, smoothed, strict=True):
            err = _sigmoid(intercept + coef * score) - target
            grad_a += err * score
            grad_b += err
        # Anchor calibration toward identity (coef=1.0, intercept=0.0) on finite splits
        coef -= 0.05 * (grad_a * inv_n + 0.25 * (coef - 1.0))
        intercept -= 0.05 * (grad_b * inv_n + 0.25 * intercept)
        coef = max(0.05, min(5.0, coef))
    cal = _PlattCalibrator(coef, intercept)
    numeric = tuple(1.0 if y else 0.0 for y in labels)
    raw_ll = sum(
        _log_loss(_sigmoid(score), y) for score, y in zip(scores, numeric, strict=True)
    ) / len(scores)
    cal_ll = sum(
        _log_loss(cal.calibrate_score(score), y)
        for score, y in zip(scores, numeric, strict=True)
    ) / len(scores)
    return cal if cal_ll <= raw_ll + 1e-6 else None


def _predict_batch(
    model: _LinearModel,
    calibrator: _PlattCalibrator | None,
    examples: tuple[FiveMinExample, ...],
) -> tuple[float, ...] | None:
    probs: list[float] = []
    for ex in examples:
        score = model.score_from_map(ex.feature_map)
        if score is None:
            return None
        probs.append(
            calibrator.calibrate_score(score) if calibrator is not None else _sigmoid(score)
        )
    return tuple(probs)


def _evaluate_go_gates(
    *,
    winner: TwoSidedMetrics,
    base: TwoSidedMetrics,
    clob: TwoSidedMetrics | None,
    clob_coverage: float,
    folds: tuple[FiveMinFoldSummary, ...],
    uncertainty: BootstrapUncertainty | None = None,
) -> tuple[tuple[str, ...], tuple[dict[str, str], ...]]:
    del clob  # F11: Always compare winner against CLOB on the exact matched subset.
    failed: list[str] = []
    if winner.brier >= base.brier:
        failed.append("BRIER_NOT_BETTER_THAN_BASE_RATE")
    if winner.log_loss >= base.log_loss:
        failed.append("LOGLOSS_NOT_BETTER_THAN_BASE_RATE")

    # F11: Fail closed if CLOB benchmark coverage is insufficient; otherwise compare matched subset.
    effective_clob_cov = winner.clob_coverage if winner.conditions > 0 else clob_coverage
    clob_comparable = (
        winner.matched_clob_count > 0
        and effective_clob_cov >= MINIMUM_PRICING_COVERAGE
        and winner.matched_model_brier is not None
        and winner.matched_clob_brier is not None
        and winner.matched_model_log_loss is not None
        and winner.matched_clob_log_loss is not None
    )
    if not clob_comparable:
        failed.append("INSUFFICIENT_CLOB_BENCHMARK_COVERAGE")
    else:
        assert winner.matched_model_brier is not None
        assert winner.matched_clob_brier is not None
        assert winner.matched_model_log_loss is not None
        assert winner.matched_clob_log_loss is not None
        beats_clob = (winner.matched_model_brier < winner.matched_clob_brier) or (
            winner.matched_model_log_loss < winner.matched_clob_log_loss
        )
        if not beats_clob:
            failed.append("DOES_NOT_BEAT_CLOB_IMPLIED_PROB")

    if winner.ece > MAXIMUM_ACCEPTABLE_ECE:
        failed.append("CALIBRATION_ECE_TOO_HIGH")
    if winner.pricing_coverage < MINIMUM_PRICING_COVERAGE:
        failed.append("INSUFFICIENT_ECONOMIC_PRICING_COVERAGE")
    elif (
        winner.trade_count == 0
        or winner.realized_after_cost_ev is None
        or winner.realized_after_cost_ev <= 0.0
    ):
        failed.append("OOS_REALIZED_EV_NOT_POSITIVE")

    # F10: Bootstrap uncertainty explicitly gates GO.
    if uncertainty is None or uncertainty.status != "OK":
        failed.append("BOOTSTRAP_UNCERTAINTY_INSUFFICIENT_TRADES")
    elif (
        uncertainty.realized_ev_p50 is None
        or uncertainty.realized_ev_p50 <= 0.0
        or uncertainty.positive_ev_fraction is None
        or uncertainty.positive_ev_fraction < MINIMUM_BOOTSTRAP_POSITIVE_EV_FRACTION
    ):
        failed.append("BOOTSTRAP_EV_UNCERTAINTY_TOO_HIGH")

    if folds:
        positive_folds = sum(
            1
            for f in folds
            if f.challenger_brier < f.base_brier and f.challenger_log_loss < f.base_log_loss
        )
        if positive_folds < max(1, len(folds) // 2):
            failed.append("WALK_FORWARD_NOT_STABLE")

    def row(name: str, code: str, evidence: str) -> dict[str, str]:
        return {"gate": name, "result": "FAIL" if code in failed else "PASS", "evidence": evidence}

    if clob_comparable:
        assert winner.matched_model_brier is not None
        assert winner.matched_clob_brier is not None
        assert winner.matched_model_log_loss is not None
        assert winner.matched_clob_log_loss is not None
        clob_evidence = (
            f"matched={winner.matched_clob_count} (excl={winner.excluded_from_clob_count}), "
            f"brier={winner.matched_model_brier:.5f} vs clob={winner.matched_clob_brier:.5f}, "
            f"ll={winner.matched_model_log_loss:.5f} vs clob={winner.matched_clob_log_loss:.5f}"
        )
        clob_gate_code = "DOES_NOT_BEAT_CLOB_IMPLIED_PROB"
    else:
        clob_evidence = (
            f"matched={winner.matched_clob_count}/{winner.conditions} "
            f"({effective_clob_cov:.2%} < {MINIMUM_PRICING_COVERAGE:.0%})"
        )
        clob_gate_code = "INSUFFICIENT_CLOB_BENCHMARK_COVERAGE"

    unc_gate_code = (
        "BOOTSTRAP_UNCERTAINTY_INSUFFICIENT_TRADES"
        if "BOOTSTRAP_UNCERTAINTY_INSUFFICIENT_TRADES" in failed
        else "BOOTSTRAP_EV_UNCERTAINTY_TOO_HIGH"
    )
    unc_evidence = (
        f"method={uncertainty.method}, block={uncertainty.block_length}, "
        f"p05={_fmt_opt(uncertainty.realized_ev_p05)}, "
        f"p50={_fmt_opt(uncertainty.realized_ev_p50)}, "
        f"p95={_fmt_opt(uncertainty.realized_ev_p95)}, "
        f"pos_frac={_fmt_opt(uncertainty.positive_ev_fraction)}"
        if uncertainty is not None
        else "uncertainty unavailable"
    )
    table = (
        row(
            "Brier beats BASE_RATE",
            "BRIER_NOT_BETTER_THAN_BASE_RATE",
            f"{winner.brier:.5f} vs {base.brier:.5f}",
        ),
        row(
            "LogLoss beats BASE_RATE",
            "LOGLOSS_NOT_BETTER_THAN_BASE_RATE",
            f"{winner.log_loss:.5f} vs {base.log_loss:.5f}",
        ),
        row("Beats CLOB_IMPLIED_PROB (matched)", clob_gate_code, clob_evidence),
        row(
            "Calibration ECE",
            "CALIBRATION_ECE_TOO_HIGH",
            f"ECE={winner.ece:.4f} <= {MAXIMUM_ACCEPTABLE_ECE}",
        ),
        row(
            "Two-sided pricing coverage",
            "INSUFFICIENT_ECONOMIC_PRICING_COVERAGE",
            f"{winner.pricing_coverage:.2%} >= {MINIMUM_PRICING_COVERAGE:.0%}",
        ),
        row(
            "OOS edge-filtered realized EV > 0",
            "OOS_REALIZED_EV_NOT_POSITIVE",
            f"trades={winner.trade_count}, ev={_fmt_opt(winner.realized_after_cost_ev)}",
        ),
        row("Bootstrap EV uncertainty", unc_gate_code, unc_evidence),
        row("Walk-forward stability", "WALK_FORWARD_NOT_STABLE", f"folds={len(folds)}"),
    )
    return tuple(failed), table


def _bootstrap_trade_uncertainty(
    examples: tuple[FiveMinExample, ...],
    probabilities: tuple[float, ...],
    *,
    min_net_edge: float,
    uncertainty_buffer: float,
    seed: int | None = None,
    resamples: int = BOOTSTRAP_RESAMPLES,
) -> BootstrapUncertainty:
    """Seedable circular block bootstrap over chronologically ordered OOS trades (F10)."""

    ordered_trades: list[tuple[datetime, str, float]] = []
    for ex, p_up in zip(examples, probabilities, strict=True):
        if not ex.valuation.both_sides_priced:
            continue
        assert ex.valuation.up_all_in_cost is not None
        assert ex.valuation.down_all_in_cost is not None
        up_edge = p_up - ex.valuation.up_all_in_cost - uncertainty_buffer
        down_edge = (1.0 - p_up) - ex.valuation.down_all_in_cost - uncertainty_buffer
        best_up = up_edge >= down_edge
        best_edge = up_edge if best_up else down_edge
        if best_edge < min_net_edge:
            continue
        cost = ex.valuation.up_all_in_cost if best_up else ex.valuation.down_all_in_cost
        pnl = (1.0 - cost) if (ex.outcome_up is best_up) else -cost
        ordered_trades.append((ex.observed_at, ex.condition_id, pnl))

    ordered_trades.sort(key=lambda item: (item[0], item[1]))
    trade_pnls = [item[2] for item in ordered_trades]
    seed_ids = [f"{item[1]}@{item[0].isoformat()}" for item in ordered_trades]
    n = len(trade_pnls)
    if n < 5:
        return BootstrapUncertainty(
            status="INSUFFICIENT_TRADES",
            resamples=0,
            trade_count=n,
            realized_ev_p05=None,
            realized_ev_p50=None,
            realized_ev_p95=None,
            replay_pnl_p05=None,
            replay_pnl_p50=None,
            replay_pnl_p95=None,
            method="circular_block_bootstrap",
            block_length=1,
            positive_ev_fraction=None,
            seed=seed,
        )

    effective_seed = (
        seed
        if seed is not None
        else int(hashlib.sha256("|".join(seed_ids).encode()).hexdigest()[:16], 16)
    )
    rng = random.Random(effective_seed)
    # Circular moving block bootstrap preserves serial dependence across adjacent 5m windows
    # without edge bias or power-of-two LCG modulo collapse.
    block_length = max(2, min(n // 2, round(n ** (1.0 / 3.0))))
    ev_samples: list[float] = []
    pnl_samples: list[float] = []
    for _ in range(resamples):
        total_pnl = 0.0
        drawn = 0
        while drawn < n:
            start = rng.randrange(n)
            take = min(block_length, n - drawn)
            for offset in range(take):
                total_pnl += trade_pnls[(start + offset) % n]
            drawn += take
        ev_samples.append(total_pnl / n)
        pnl_samples.append(total_pnl)
    positive_ev_fraction = sum(1 for ev in ev_samples if ev > 0.0) / len(ev_samples)
    return BootstrapUncertainty(
        status="OK",
        resamples=resamples,
        trade_count=n,
        realized_ev_p05=_percentile(ev_samples, 0.05),
        realized_ev_p50=_percentile(ev_samples, 0.50),
        realized_ev_p95=_percentile(ev_samples, 0.95),
        replay_pnl_p05=_percentile(pnl_samples, 0.05),
        replay_pnl_p50=_percentile(pnl_samples, 0.50),
        replay_pnl_p95=_percentile(pnl_samples, 0.95),
        method="circular_block_bootstrap",
        block_length=block_length,
        positive_ev_fraction=positive_ev_fraction,
        seed=effective_seed,
    )


def _build_artifact_payload(
    *,
    asset: Asset,
    dataset: FiveMinDataset,
    selected_checkpoint: int,
    selected_regularization: str,
    l2_penalty: float,
    model: _LinearModel,
    calibrator: _PlattCalibrator | None,
    min_net_edge: float,
    uncertainty_buffer: float,
    benchmarks: Mapping[str, TwoSidedMetrics],
    uncertainty: BootstrapUncertainty | None = None,
    gate_table: tuple[dict[str, str], ...],
    failed_gates: tuple[str, ...],
    verdict: str,
    marker: str,
    checkpoint_tolerance_seconds: float = DEFAULT_CHECKPOINT_TOLERANCE_SECONDS,
) -> dict[str, object]:
    body: dict[str, object] = {
        "artifact_schema_version": FIVE_MIN_ARTIFACT_SCHEMA_VERSION,
        "model_id": f"FIVE_MIN_{asset.value}_{selected_checkpoint}S_{model.model_family}",
        "asset": asset.value,
        "horizon": Horizon.FIVE_MINUTES.value,
        "feature_schema_version": dataset.schema_version,
        "selected_checkpoint": selected_checkpoint,
        "checkpoint_tolerance_seconds": checkpoint_tolerance_seconds,
        "selected_regularization": selected_regularization,
        "l2_penalty": l2_penalty,
        "dataset": dataset.as_dict(),
        "model": {
            "family": model.model_family,
            "feature_names": list(model.feature_names),
            "coefficients": list(model.coefficients),
            "intercept": model.intercept,
            "phi_weight": model.phi_weight,
            "scaler": {
                "means": list(model.scaler.means),
                "scales": list(model.scaler.scales),
            },
            "platt_calibrator": (
                None
                if calibrator is None
                else {"coefficient": calibrator.coefficient, "intercept": calibrator.intercept}
            ),
        },
        "decision_policy": {
            "min_net_edge": min_net_edge,
            "uncertainty_buffer": uncertainty_buffer,
            "checkpoint_tolerance_seconds": checkpoint_tolerance_seconds,
            "selection_rule": "argmax_two_sided_net_edge_with_abstain",
        },
        "benchmarks": {k: v.as_dict() for k, v in benchmarks.items()},
        "uncertainty": uncertainty.as_dict() if uncertainty is not None else None,
        "go_no_go": {
            "verdict": verdict,
            "marker": marker,
            "failed_gates": list(failed_gates),
            "gate_table": list(gate_table),
        },
        "artifact_status": "RESEARCH_ONLY",
        "execution_permission": "NONE",
        "real_order_submission": False,
    }
    body["artifact_checksum"] = _compute_artifact_checksum(body)
    return body


def _compute_artifact_checksum(payload: Mapping[str, object]) -> str:
    canonical = {k: v for k, v in payload.items() if k != "artifact_checksum"}
    normalized = json.loads(json.dumps(canonical))
    encoded = json.dumps(normalized, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def _unavailable_artifact(reason: str, asset: Asset, path_str: str) -> FiveMinModelArtifact:
    return FiveMinModelArtifact(
        status="UNAVAILABLE",
        reason=reason,
        model_id=f"FIVE_MIN_{asset.value}_UNAVAILABLE",
        asset=asset,
        horizon=Horizon.FIVE_MINUTES,
        artifact_checksum=None,
        feature_schema_version=DIRECTIONAL_FEATURE_SCHEMA_V2,
        selected_checkpoint=None,
        model_family=None,
        feature_names=(),
        model=None,
        calibrator=None,
        min_net_edge=DEFAULT_MIN_NET_EDGE,
        uncertainty_buffer=DEFAULT_UNCERTAINTY_BUFFER,
        payload={"artifact_path": path_str, "reason": reason, "execution_permission": "NONE"},
    )


def _insufficient(
    dataset: FiveMinDataset, marker: str, reason: str
) -> FiveMinTrainingResult:
    return FiveMinTrainingResult(
        asset=dataset.asset,
        verdict="INSUFFICIENT_EVIDENCE",
        marker=marker,
        dataset=dataset,
        selected_checkpoint=None,
        selected_model_family=None,
        selected_regularization=None,
        selected_feature_names=(),
        development_folds=(),
        benchmarks={},
        winner_metrics=None,
        uncertainty=None,
        gate_table=({"gate": "Evidence", "result": "FAIL", "evidence": reason},),
        failed_gates=(reason,),
        artifact_payload=None,
    )


def _no_go(
    dataset: FiveMinDataset, marker: str, reasons: tuple[str, ...]
) -> FiveMinTrainingResult:
    return FiveMinTrainingResult(
        asset=dataset.asset,
        verdict="NO_GO",
        marker=marker,
        dataset=dataset,
        selected_checkpoint=None,
        selected_model_family=None,
        selected_regularization=None,
        selected_feature_names=(),
        development_folds=(),
        benchmarks={},
        winner_metrics=None,
        uncertainty=None,
        gate_table=tuple(
            {"gate": reason, "result": "FAIL", "evidence": reason} for reason in reasons
        ),
        failed_gates=reasons,
        artifact_payload=None,
    )


def _checkpoint_rows(
    db_path: Path,
    *,
    asset: Asset,
    max_observed_at: datetime | None,
) -> tuple[sqlite3.Row, ...]:
    if not db_path.exists():
        raise FileNotFoundError(str(db_path))
    uri = f"file:{db_path.resolve().as_posix()}?mode=ro"
    with sqlite3.connect(uri, uri=True) as connection:
        connection.row_factory = sqlite3.Row
        clauses = ["asset=?", "horizon=?", "outcome_json IS NOT NULL"]
        params: list[object] = [asset.value, Horizon.FIVE_MINUTES.value]
        if max_observed_at is not None:
            clauses.append("observed_at<=?")
            params.append(max_observed_at.isoformat())
        where = " AND ".join(clauses)
        try:
            return tuple(
                connection.execute(
                    f"""
                    SELECT checkpoint_id,condition_id,checkpoint_target_tte_seconds,
                           feature_schema_version,observed_at,actual_tte_seconds,
                           payload_json,outcome_json,outcome_attached_at
                    FROM directional_checkpoint_observations
                    WHERE {where}
                    ORDER BY observed_at ASC, condition_id ASC, checkpoint_target_tte_seconds ASC
                    """,
                    tuple(params),
                ).fetchall()
            )
        except sqlite3.OperationalError:
            return ()


def _extract_two_sided_valuation(payload: Mapping[str, object]) -> TwoSidedValuation:
    val = payload.get("valuation_pricing")
    if not isinstance(val, dict):
        return TwoSidedValuation(None, None, None)
    up_cost = _prob_float(val.get("up_all_in_cost"))
    down_cost = _prob_float(val.get("down_all_in_cost"))
    implied = _prob_float(val.get("implied_p_up_mid"))
    up_spread = _finite_float(val.get("up_spread"))
    down_spread = _finite_float(val.get("down_spread"))
    up_fill_fraction = _finite_float(val.get("up_fill_fraction"))
    down_fill_fraction = _finite_float(val.get("down_fill_fraction"))
    fee_mode = str(val["fee_formula_mode"]) if val.get("fee_formula_mode") is not None else None
    return TwoSidedValuation(
        up_all_in_cost=up_cost,
        down_all_in_cost=down_cost,
        implied_p_up_mid=implied,
        up_spread=up_spread,
        down_spread=down_spread,
        fee_formula_mode=fee_mode,
        up_fill_fraction=up_fill_fraction,
        down_fill_fraction=down_fill_fraction,
    )


def _chronological_holdout(
    conditions: tuple[FiveMinCondition, ...],
) -> tuple[tuple[FiveMinCondition, ...], tuple[FiveMinCondition, ...]]:
    split = max(1, int(len(conditions) * 0.8))
    if split >= len(conditions):
        split = len(conditions) - 1
    return conditions[:split], conditions[split:]


def _walk_forward_folds(
    conditions: tuple[FiveMinCondition, ...],
) -> tuple[tuple[tuple[FiveMinCondition, ...], tuple[FiveMinCondition, ...]], ...]:
    count = len(conditions)
    if count >= 160:
        fold_count = 4
    elif count >= 90:
        fold_count = 3
    elif count >= 25:
        fold_count = 2
    else:
        return ()
    folds: list[tuple[tuple[FiveMinCondition, ...], tuple[FiveMinCondition, ...]]] = []
    for index in range(1, fold_count + 1):
        train_end = int(count * index / (fold_count + 1))
        val_end = int(count * (index + 1) / (fold_count + 1))
        train = conditions[:train_end]
        val = conditions[train_end:val_end]
        if train and val:
            folds.append((train, val))
    return tuple(folds)


def _dataset_fingerprint(
    asset: Asset,
    code_sha: str,
    schema_version: str,
    conditions: tuple[FiveMinCondition, ...],
) -> str:
    payload = [
        {
            "condition_id": c.condition_id,
            "chronology": c.chronology.isoformat(),
            "outcome_up": c.outcome_up,
            "targets": {
                str(t): {
                    "checkpoint_id": ex.checkpoint_id,
                    "observed_at": ex.observed_at.isoformat(),
                    "features": sorted(ex.feature_map.items()),
                }
                for t, ex in sorted(c.examples_by_target.items())
            },
        }
        for c in conditions
    ]
    encoded = json.dumps(
        {
            "asset": asset.value,
            "horizon": Horizon.FIVE_MINUTES.value,
            "code_sha": code_sha,
            "schema_version": schema_version,
            "conditions": payload,
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode()
    return hashlib.sha256(encoded).hexdigest()


def _feature_map_with_ts(raw: object) -> dict[str, tuple[float, datetime | None]]:
    result: dict[str, tuple[float, datetime | None]] = {}
    if not isinstance(raw, list):
        return result
    for item in raw:
        if not isinstance(item, dict):
            continue
        name = item.get("name")
        if not isinstance(name, str) or not name:
            continue
        val = _finite_float(item.get("value"))
        if val is None:
            continue
        result[name] = (val, _optional_datetime(item.get("source_ts")))
    return result


def _both_classes(examples: tuple[FiveMinExample, ...]) -> bool:
    ups = sum(1 for ex in examples if ex.outcome_up)
    return 0 < ups < len(examples)


def _sigmoid(x: float) -> float:
    clamped = max(-40.0, min(40.0, x))
    return 1.0 / (1.0 + math.exp(-clamped))


def _logit(p: float) -> float:
    clamped = min(1.0 - _PROB_EPS, max(_PROB_EPS, p))
    return math.log(clamped / (1.0 - clamped))


def _log_loss(probability: float, label: float) -> float:
    clipped = min(1.0 - _NEAR_ZERO, max(_NEAR_ZERO, probability))
    return -(label * math.log(clipped) + (1.0 - label) * math.log(1.0 - clipped))


def _ece(probabilities: tuple[float, ...], labels: tuple[float, ...]) -> float:
    total = len(probabilities)
    if total == 0:
        return 0.0
    bins = max(2, min(10, total // 15))
    ordered = sorted(zip(probabilities, labels, strict=True), key=lambda item: item[0])
    result = 0.0
    for idx in range(bins):
        start = (idx * total) // bins
        end = ((idx + 1) * total) // bins
        members = ordered[start:end]
        if members:
            conf = sum(m[0] for m in members) / len(members)
            obs = sum(m[1] for m in members) / len(members)
            result += (len(members) / total) * abs(conf - obs)
    return result


def _maximum_drawdown(pnls: list[float]) -> float:
    equity = peak = worst = 0.0
    for pnl in pnls:
        equity += pnl
        peak = max(peak, equity)
        worst = max(worst, peak - equity)
    return worst


def _percentile(values: list[float], pct: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, round((len(ordered) - 1) * pct)))
    return ordered[idx]


def _json_object(raw: str) -> dict[str, object]:
    if not raw:
        return {}
    parsed = json.loads(raw)
    return parsed if isinstance(parsed, dict) else {}


def _parse_datetime(raw: str) -> datetime:
    dt = datetime.fromisoformat(raw)
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


def _optional_datetime(raw: object) -> datetime | None:
    if not isinstance(raw, str) or not raw:
        return None
    try:
        return _parse_datetime(raw)
    except ValueError:
        return None


def _finite_float(raw: object) -> float | None:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        val = float(str(raw))
    except (TypeError, ValueError):
        return None
    return val if math.isfinite(val) else None


def _prob_float(raw: object) -> float | None:
    val = _finite_float(raw)
    return val if val is not None and 0.0 < val < 1.0 else None


def _require_dict(payload: Mapping[str, object], key: str) -> dict[str, object]:
    val = payload.get(key)
    if not isinstance(val, dict):
        raise ValueError(f"MISSING_OBJECT:{key}")
    return val


def _require_list(payload: Mapping[str, object], key: str) -> list[object]:
    val = payload.get(key)
    if not isinstance(val, list) or not val:
        raise ValueError(f"MISSING_LIST:{key}")
    return val


def _float_tuple(payload: Mapping[str, object], key: str, width: int) -> tuple[float, ...]:
    items = _require_list(payload, key)
    if len(items) != width:
        raise ValueError(f"LENGTH_MISMATCH:{key}")
    out: list[float] = []
    for item in items:
        val = _finite_float(item)
        if val is None:
            raise ValueError(f"INVALID_FLOAT:{key}")
        out.append(val)
    return tuple(out)


def _increment(counts: dict[str, int], key: str) -> None:
    counts[key] = counts.get(key, 0) + 1


def _fmt_opt(value: float | None) -> str:
    return "NA" if value is None else f"{value:.4f}"
