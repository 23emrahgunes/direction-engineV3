"""Verified runtime loader and inference for FIVE_MIN_MODEL_ARTIFACT_V2 models.

Zero external dependencies, zero network/order/unsafe-deserialization code.
Supports both L2_LOGISTIC and RESIDUAL_LOGISTIC_ON_PHI with continuous Platt
calibration and strict SHA-256 integrity checks.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Final

from direction_engine_v3.domain import Asset, FeatureVector, Horizon, ProbabilityForecast
from direction_engine_v3.domain._validation import require_text, require_utc
from direction_engine_v3.market_data import MarketBucket
from direction_engine_v3.models.logistic import feature_schema_hash

FIVE_MIN_ARTIFACT_SCHEMA_VERSION: Final = "FIVE_MIN_MODEL_ARTIFACT_V2"
FIVE_MIN_MODEL_ID_PREFIX: Final = "FIVE_MIN_"
DEFAULT_CHECKPOINT_TOLERANCE_SECONDS: Final = 12.0
_SUPPORTED_FAMILIES: Final = frozenset({"L2_LOGISTIC", "RESIDUAL_LOGISTIC_ON_PHI"})
_PROB_EPS: Final = 1e-6
_MIN_PROB: Final = Decimal("0.0001")
_MAX_PROB: Final = Decimal("0.9999")
_ONE: Final = Decimal("1")


@dataclass(frozen=True, slots=True)
class FiveMinRuntimeArtifact:
    """Immutable, SHA-256-verified 5m model artifact ready for runtime inference."""

    model_id: str
    asset: Asset
    horizon: Horizon
    artifact_checksum: str
    feature_schema_version: str
    selected_checkpoint: int
    model_family: str
    feature_names: tuple[str, ...]
    means: tuple[float, ...]
    scales: tuple[float, ...]
    coefficients: tuple[float, ...]
    intercept: float
    phi_weight: float | None
    platt_coefficient: float | None
    platt_intercept: float | None
    min_net_edge: float
    uncertainty_buffer: float
    trained_through: datetime
    sample_count: int
    go_verdict: str
    source_path: str
    checkpoint_tolerance_seconds: float = DEFAULT_CHECKPOINT_TOLERANCE_SECONDS

    def __post_init__(self) -> None:
        require_text("model_id", self.model_id)
        require_text("artifact_checksum", self.artifact_checksum)
        require_text("feature_schema_version", self.feature_schema_version)
        require_text("go_verdict", self.go_verdict)
        require_text("source_path", self.source_path)
        if not isinstance(self.asset, Asset):
            raise TypeError("asset must be Asset")
        if self.horizon is not Horizon.FIVE_MINUTES:
            raise ValueError("FiveMinRuntimeArtifact supports only 5m horizon")
        if self.model_family not in _SUPPORTED_FAMILIES:
            raise ValueError(f"unsupported model family: {self.model_family}")
        if self.selected_checkpoint <= 0:
            raise ValueError("selected_checkpoint must be positive")
        if (
            not math.isfinite(self.checkpoint_tolerance_seconds)
            or self.checkpoint_tolerance_seconds <= 0.0
        ):
            raise ValueError("checkpoint_tolerance_seconds must be positive and finite")
        require_utc("trained_through", self.trained_through)
        if isinstance(self.sample_count, bool) or self.sample_count < 1:
            raise ValueError("sample_count must be a positive integer")
        # Reuses strict Polymarket/CLOB feature-name boundary check
        feature_schema_hash(self.feature_names)
        width = len(self.feature_names)
        if (
            len(self.means) != width
            or len(self.scales) != width
            or len(self.coefficients) != width
        ):
            raise ValueError("scaler and coefficient lengths must match feature_names")
        if any(not math.isfinite(val) for val in self.means):
            raise ValueError("scaler means must be finite")
        if any((not math.isfinite(val)) or val <= 0.0 for val in self.scales):
            raise ValueError("scaler scales must be finite and positive")
        if any(not math.isfinite(val) for val in self.coefficients):
            raise ValueError("coefficients must be finite")
        if not math.isfinite(self.intercept):
            raise ValueError("intercept must be finite")
        if self.model_family == "RESIDUAL_LOGISTIC_ON_PHI":
            if self.phi_weight is None or not math.isfinite(self.phi_weight):
                raise ValueError("RESIDUAL_LOGISTIC_ON_PHI requires finite phi_weight")
        elif self.phi_weight is not None and not math.isfinite(self.phi_weight):
            raise ValueError("phi_weight must be finite when provided")
        if (self.platt_coefficient is None) != (self.platt_intercept is None):
            raise ValueError("platt_coefficient and platt_intercept must both be set or None")
        if self.platt_coefficient is not None and (
            not math.isfinite(self.platt_coefficient)
            or self.platt_intercept is None
            or not math.isfinite(self.platt_intercept)
        ):
            raise ValueError("platt parameters must be finite")

    def is_within_checkpoint_window(self, *, time_remaining_seconds: float) -> bool:
        """Return True iff remaining time falls within the artifact's validated checkpoint."""

        if not math.isfinite(time_remaining_seconds):
            return False
        return (
            abs(time_remaining_seconds - float(self.selected_checkpoint))
            <= self.checkpoint_tolerance_seconds
        )

    @property
    def bucket(self) -> MarketBucket:
        return MarketBucket(self.asset, self.horizon)

    @property
    def calibration_version(self) -> str:
        prefix = "PLATT" if self.platt_coefficient is not None else "RAW_LOGIT"
        return f"{prefix}:{self.artifact_checksum[:12]}"

    def score_feature_map(self, feature_map: Mapping[str, float]) -> float:
        total = self.intercept
        for name, mean, scale, coef in zip(
            self.feature_names,
            self.means,
            self.scales,
            self.coefficients,
            strict=True,
        ):
            val = feature_map.get(name)
            if val is None or not math.isfinite(val):
                raise ValueError(f"MISSING_REQUIRED_FEATURE:{name}")
            total += coef * ((val - mean) / scale)
        if self.model_family == "RESIDUAL_LOGISTIC_ON_PHI":
            phi_val = feature_map.get("binary_fair_prob_normal")
            if phi_val is None or not math.isfinite(phi_val) or self.phi_weight is None:
                raise ValueError("MISSING_REQUIRED_FEATURE:binary_fair_prob_normal")
            total += self.phi_weight * _logit(phi_val)
        return total

    def predict_probabilities(self, features: FeatureVector) -> tuple[Decimal, Decimal]:
        if features.asset is not self.asset or features.horizon is not self.horizon:
            raise ValueError("FEATURE_BUCKET_MISMATCH")
        if features.feature_set_version != self.feature_schema_version:
            raise ValueError("FEATURE_SCHEMA_MISMATCH")
        if features.generated_at <= self.trained_through:
            raise ValueError("FORECAST_BEFORE_TRAINING_CUTOFF")
        feature_map: dict[str, float] = {}
        for item in features.features:
            numeric = float(item.value)
            if math.isfinite(numeric):
                feature_map[item.name] = numeric
        score = self.score_feature_map(feature_map)
        raw_p = _sigmoid(score)
        if self.platt_coefficient is not None and self.platt_intercept is not None:
            cal_p = _sigmoid(self.platt_intercept + self.platt_coefficient * score)
        else:
            cal_p = raw_p
        raw_dec = _clamp_prob(raw_p)
        cal_dec = _clamp_prob(cal_p)
        return raw_dec, cal_dec

    def forecast(
        self,
        features: FeatureVector,
        *,
        generated_at: datetime,
    ) -> ProbabilityForecast:
        _, cal_p = self.predict_probabilities(features)
        return ProbabilityForecast(
            market_id=features.market_id,
            asset=features.asset,
            horizon=features.horizon,
            p_up=cal_p,
            p_down=_ONE - cal_p,
            model_version=self.model_id,
            calibration_version=self.calibration_version,
            feature_set_version=features.feature_set_version,
            feature_as_of=features.generated_at,
            generated_at=generated_at,
        )


def compute_v2_artifact_checksum(payload: Mapping[str, object]) -> str:
    canonical = {key: value for key, value in payload.items() if key != "artifact_checksum"}
    normalized = json.loads(json.dumps(canonical))
    encoded = json.dumps(normalized, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def load_verified_5m_artifact(path: Path) -> FiveMinRuntimeArtifact:
    """Load and SHA-256 verify a persisted FIVE_MIN_MODEL_ARTIFACT_V2 file."""

    if not path.exists():
        raise FileNotFoundError(f"ARTIFACT_MISSING:{path}")
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("ARTIFACT_NOT_OBJECT")
    if raw.get("artifact_schema_version") != FIVE_MIN_ARTIFACT_SCHEMA_VERSION:
        raise ValueError("SCHEMA_VERSION_MISMATCH")
    expected_checksum = compute_v2_artifact_checksum(raw)
    if raw.get("artifact_checksum") != expected_checksum:
        raise ValueError("ARTIFACT_CHECKSUM_MISMATCH")

    asset = Asset(str(raw["asset"]))
    horizon = Horizon(str(raw["horizon"]))
    if horizon is not Horizon.FIVE_MINUTES:
        raise ValueError("HORIZON_MISMATCH")
    model_id = str(raw["model_id"])
    feature_schema_version = str(raw["feature_schema_version"])
    selected_checkpoint = int(str(raw["selected_checkpoint"]))

    model_obj = _require_dict(raw, "model")
    model_family = str(model_obj["family"])
    feature_names = tuple(str(name) for name in _require_list(model_obj, "feature_names"))
    scaler_obj = _require_dict(model_obj, "scaler")
    means = _float_tuple(scaler_obj, "means", len(feature_names))
    scales = _float_tuple(scaler_obj, "scales", len(feature_names))
    coefficients = _float_tuple(model_obj, "coefficients", len(feature_names))
    intercept = _require_float(model_obj, "intercept")

    phi_raw = model_obj.get("phi_weight")
    phi_weight = None if phi_raw is None else _parse_finite_float(phi_raw, "phi_weight")

    platt_raw = model_obj.get("platt_calibrator")
    platt_coef: float | None = None
    platt_intercept: float | None = None
    if isinstance(platt_raw, dict):
        platt_coef = _require_float(platt_raw, "coefficient")
        platt_intercept = _require_float(platt_raw, "intercept")

    policy_obj = _require_dict(raw, "decision_policy")
    min_net_edge = _require_float(policy_obj, "min_net_edge")
    uncertainty_buffer = _require_float(policy_obj, "uncertainty_buffer")
    tol_raw = policy_obj.get(
        "checkpoint_tolerance_seconds", raw.get("checkpoint_tolerance_seconds")
    )
    checkpoint_tolerance = (
        DEFAULT_CHECKPOINT_TOLERANCE_SECONDS
        if tol_raw is None
        else _parse_finite_float(tol_raw, "checkpoint_tolerance_seconds")
    )

    dataset_obj = _require_dict(raw, "dataset")
    latest_raw = dataset_obj.get("latest")
    if not isinstance(latest_raw, str) or not latest_raw:
        raise ValueError("MISSING_DATASET_LATEST")
    trained_through = _parse_utc(latest_raw)
    sample_count = int(str(dataset_obj["unique_conditions"]))

    go_obj = _require_dict(raw, "go_no_go")
    go_verdict = str(go_obj["verdict"])

    return FiveMinRuntimeArtifact(
        model_id=model_id,
        asset=asset,
        horizon=horizon,
        artifact_checksum=expected_checksum,
        feature_schema_version=feature_schema_version,
        selected_checkpoint=selected_checkpoint,
        model_family=model_family,
        feature_names=feature_names,
        means=means,
        scales=scales,
        coefficients=coefficients,
        intercept=intercept,
        phi_weight=phi_weight,
        platt_coefficient=platt_coef,
        platt_intercept=platt_intercept,
        min_net_edge=min_net_edge,
        uncertainty_buffer=uncertainty_buffer,
        trained_through=trained_through,
        sample_count=sample_count,
        go_verdict=go_verdict,
        source_path=str(path),
        checkpoint_tolerance_seconds=checkpoint_tolerance,
    )


def discover_5m_artifacts(
    artifact_dir: Path,
) -> tuple[dict[MarketBucket, FiveMinRuntimeArtifact], dict[MarketBucket, str]]:
    """Scan artifact_dir for per-asset 5m v2 artifacts; reject tampered files fail-closed."""

    loaded: dict[MarketBucket, FiveMinRuntimeArtifact] = {}
    rejected: dict[MarketBucket, str] = {}
    if not artifact_dir.exists():
        return loaded, rejected
    for asset in Asset:
        bucket = MarketBucket(asset, Horizon.FIVE_MINUTES)
        candidate = artifact_dir / f"{asset.value.lower()}_5m_v2_artifact.json"
        if not candidate.exists():
            continue
        try:
            artifact = load_verified_5m_artifact(candidate)
            if artifact.bucket != bucket:
                raise ValueError(f"ARTIFACT_BUCKET_MISMATCH:{artifact.asset.value}")
            loaded[bucket] = artifact
        except Exception as exc:
            rejected[bucket] = f"V2_ARTIFACT_REJECTED:{exc}"
    return loaded, rejected


def _sigmoid(x: float) -> float:
    clamped = max(-40.0, min(40.0, x))
    return 1.0 / (1.0 + math.exp(-clamped))


def _logit(p: float) -> float:
    clamped = min(1.0 - _PROB_EPS, max(_PROB_EPS, p))
    return math.log(clamped / (1.0 - clamped))


def _clamp_prob(prob: float) -> Decimal:
    dec = Decimal(f"{prob:.10f}")
    return max(_MIN_PROB, min(_MAX_PROB, dec))


def _parse_utc(raw: str) -> datetime:
    dt = datetime.fromisoformat(raw)
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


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


def _parse_finite_float(raw: object, key: str) -> float:
    if raw is None or isinstance(raw, bool):
        raise ValueError(f"INVALID_FLOAT:{key}")
    try:
        val = float(str(raw))
    except (TypeError, ValueError) as exc:
        raise ValueError(f"INVALID_FLOAT:{key}") from exc
    if not math.isfinite(val):
        raise ValueError(f"NON_FINITE_FLOAT:{key}")
    return val


def _require_float(payload: Mapping[str, object], key: str) -> float:
    return _parse_finite_float(payload.get(key), key)


def _float_tuple(payload: Mapping[str, object], key: str, width: int) -> tuple[float, ...]:
    items = _require_list(payload, key)
    if len(items) != width:
        raise ValueError(f"LENGTH_MISMATCH:{key}")
    return tuple(_parse_finite_float(item, key) for item in items)
