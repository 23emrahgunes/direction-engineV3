"""PAPER-only Directional model loading and research baseline forecasts."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from math import exp, isfinite, log, sqrt
from pathlib import Path

from direction_engine_v3.domain import Asset, FeatureVector, Horizon, ProbabilityForecast
from direction_engine_v3.market_data import SUPPORTED_MARKET_BUCKETS, MarketBucket
from direction_engine_v3.models.artifact_v2 import (
    FiveMinRuntimeArtifact,
    discover_5m_artifacts,
)
from direction_engine_v3.models.calibration import (
    CalibrationBin,
    ReliabilityCalibrator,
)
from direction_engine_v3.models.contracts import CalibrationReadiness
from direction_engine_v3.models.logistic import LogisticArtifact, feature_schema_hash
from direction_engine_v3.models.registry import BucketModelState, TwelveBucketRegistry
from direction_engine_v3.storage import DirectionalTrainingRecord, SQLiteDirectionalCorpusRepository

PAPER_RESEARCH_BASELINE_MODEL_VERSION = "PAPER_RESEARCH_BASELINE"
PAPER_RESEARCH_BASELINE_CALIBRATION_VERSION = "PAPER_RESEARCH_BASELINE_UNPROMOTABLE"
PAPER_TRAINED_MODEL_VERSION_PREFIX = "PAPER_LOGISTIC"
PAPER_TRAINED_CALIBRATION_VERSION_PREFIX = "PAPER_RELIABILITY"

_ZERO = Decimal("0")
_ONE = Decimal("1")
_HALF = Decimal("0.5")
_MIN_PROBABILITY = Decimal("0.01")
_MAX_PROBABILITY = Decimal("0.99")
_NEAR_ZERO = 1e-12


@dataclass(frozen=True, slots=True)
class PaperBucketTrainingReport:
    asset: Asset
    horizon: Horizon
    current_count: int
    required_count: int
    state: str
    reason: str
    model_version: str | None = None
    calibration_version: str | None = None
    rejection_reasons: tuple[str, ...] = ()
    artifact_checksum: str | None = None
    model_family: str | None = None
    artifact_source: str = "CORPUS_FALLBACK"

    def as_dict(self) -> dict[str, object]:
        return {
            "asset": self.asset.value,
            "horizon": self.horizon.value,
            "current_count": self.current_count,
            "required_count": self.required_count,
            "state": self.state,
            "reason": self.reason,
            "model_version": self.model_version,
            "calibration_version": self.calibration_version,
            "rejection_reasons": list(self.rejection_reasons),
            "artifact_checksum": self.artifact_checksum,
            "model_family": self.model_family,
            "artifact_source": self.artifact_source,
            "live_ready": False,
        }


@dataclass(frozen=True, slots=True)
class PaperRegistryLoadResult:
    registry: TwelveBucketRegistry
    reports: tuple[PaperBucketTrainingReport, ...]

    def report_for(self, bucket: MarketBucket) -> PaperBucketTrainingReport:
        return next(
            item
            for item in self.reports
            if item.asset is bucket.asset and item.horizon is bucket.horizon
        )


def load_paper_registry_from_corpus(
    repository: SQLiteDirectionalCorpusRepository | None,
    *,
    minimum_samples: int = 100,
    max_records_per_bucket: int | None = None,
    artifact_dir: Path | None = None,
) -> PaperRegistryLoadResult:
    """Build exact-bucket PAPER models, preferring verified v2 5m artifacts over corpus fallback."""

    if minimum_samples < 1:
        raise ValueError("minimum_samples must be positive")
    if max_records_per_bucket is not None and max_records_per_bucket < minimum_samples:
        raise ValueError("max_records_per_bucket must be at least minimum_samples")

    loaded_v2: dict[MarketBucket, FiveMinRuntimeArtifact] = {}
    rejected_v2: dict[MarketBucket, str] = {}
    if artifact_dir is not None:
        loaded_v2, rejected_v2 = discover_5m_artifacts(artifact_dir)

    states: list[BucketModelState] = []
    reports: list[PaperBucketTrainingReport] = []
    for bucket in SUPPORTED_MARKET_BUCKETS:
        if bucket in rejected_v2:
            rejection = rejected_v2[bucket]
            readiness = CalibrationReadiness(
                bucket.asset,
                bucket.horizon,
                "REJECTED",
                0,
                False,
            )
            states.append(BucketModelState(bucket, readiness))
            reports.append(
                PaperBucketTrainingReport(
                    bucket.asset,
                    bucket.horizon,
                    0,
                    minimum_samples,
                    "REJECTED",
                    rejection,
                    rejection_reasons=(rejection,),
                    artifact_source="FIVE_MIN_V2_ARTIFACT",
                )
            )
            continue

        if bucket in loaded_v2:
            v2_artifact = loaded_v2[bucket]
            readiness = CalibrationReadiness(
                bucket.asset,
                bucket.horizon,
                v2_artifact.calibration_version,
                v2_artifact.sample_count,
                True,
            )
            states.append(
                BucketModelState(
                    bucket=bucket,
                    readiness=readiness,
                    v2_artifact=v2_artifact,
                )
            )
            reports.append(
                PaperBucketTrainingReport(
                    asset=bucket.asset,
                    horizon=bucket.horizon,
                    current_count=v2_artifact.sample_count,
                    required_count=minimum_samples,
                    state="SHADOW_CANDIDATE",
                    reason="FIVE_MIN_V2_ARTIFACT_READY",
                    model_version=v2_artifact.model_id,
                    calibration_version=v2_artifact.calibration_version,
                    artifact_checksum=v2_artifact.artifact_checksum,
                    model_family=v2_artifact.model_family,
                    artifact_source="FIVE_MIN_V2_ARTIFACT",
                )
            )
            continue

        records = (
            ()
            if repository is None
            else repository.training_ready_records(
                asset=bucket.asset,
                horizon=bucket.horizon,
                limit=max_records_per_bucket,
            )
        )
        count = len({item.condition_id for item in records})
        if count < minimum_samples:
            readiness = CalibrationReadiness(
                bucket.asset,
                bucket.horizon,
                "UNPROMOTED",
                count,
                False,
            )
            states.append(BucketModelState(bucket, readiness))
            reports.append(
                PaperBucketTrainingReport(
                    bucket.asset,
                    bucket.horizon,
                    count,
                    minimum_samples,
                    "INSUFFICIENT_SAMPLE" if count else "TRAINING_CORPUS_REQUIRED",
                    "INSUFFICIENT_OFFICIAL_LABELED_CORPUS"
                    if count
                    else "TRAINING_CORPUS_REQUIRED",
                )
            )
            continue
        try:
            artifact, calibrator = _fit_l2_logistic_bucket(bucket, records)
        except ValueError as exc:
            readiness = CalibrationReadiness(
                bucket.asset,
                bucket.horizon,
                "REJECTED",
                count,
                False,
            )
            states.append(BucketModelState(bucket, readiness))
            reports.append(
                PaperBucketTrainingReport(
                    bucket.asset,
                    bucket.horizon,
                    count,
                    minimum_samples,
                    "REJECTED",
                    str(exc),
                    rejection_reasons=(str(exc),),
                )
            )
            continue
        readiness = CalibrationReadiness(
            bucket.asset,
            bucket.horizon,
            calibrator.calibration_version,
            calibrator.sample_count,
            True,
        )
        states.append(BucketModelState(bucket, readiness, artifact, calibrator))
        reports.append(
            PaperBucketTrainingReport(
                bucket.asset,
                bucket.horizon,
                count,
                minimum_samples,
                "SHADOW_CANDIDATE",
                "PAPER_BUCKET_CHALLENGER_READY",
                artifact.model_version,
                calibrator.calibration_version,
                model_family="L2_LOGISTIC_STANDARDIZED",
                artifact_source="CORPUS_FALLBACK",
            )
        )
    return PaperRegistryLoadResult(TwelveBucketRegistry(tuple(states)), tuple(reports))


def paper_research_baseline_forecast(
    features: FeatureVector,
    *,
    generated_at: datetime,
) -> tuple[ProbabilityForecast, CalibrationReadiness]:
    """Produce a deterministic PAPER-only forecast from external/PTB features."""

    feature_map = {feature.name: feature.value for feature in features.features}
    for forbidden in ("polymarket", "clob", "contract_price"):
        if any(forbidden in name.lower() for name in feature_map):
            raise ValueError("PAPER baseline cannot consume Polymarket price alpha")
    score = (
        feature_map.get("ptb_normalized_distance", _ZERO) * Decimal("6")
        + feature_map.get("momentum", _ZERO) * Decimal("2")
        + feature_map.get("short_return", _ZERO) * Decimal("2")
        + feature_map.get("trade_imbalance", _ZERO) * Decimal("0.10")
        + feature_map.get("external_book_imbalance", _ZERO) * Decimal("0.10")
        + feature_map.get("microprice_distance", _ZERO) * Decimal("2")
        + feature_map.get("regime_score", _ZERO) * Decimal("0.05")
    )
    p_up = _clamp(_HALF + score, _MIN_PROBABILITY, _MAX_PROBABILITY)
    forecast = ProbabilityForecast(
        market_id=features.market_id,
        asset=features.asset,
        horizon=features.horizon,
        p_up=p_up,
        p_down=_ONE - p_up,
        model_version=PAPER_RESEARCH_BASELINE_MODEL_VERSION,
        calibration_version=PAPER_RESEARCH_BASELINE_CALIBRATION_VERSION,
        feature_set_version=features.feature_set_version,
        feature_as_of=features.generated_at,
        generated_at=generated_at,
    )
    readiness = CalibrationReadiness(
        features.asset,
        features.horizon,
        PAPER_RESEARCH_BASELINE_CALIBRATION_VERSION,
        0,
        True,
    )
    return forecast, readiness


def _fit_l2_logistic_bucket(
    bucket: MarketBucket,
    records: tuple[DirectionalTrainingRecord, ...],
) -> tuple[LogisticArtifact, ReliabilityCalibrator]:
    ordered = tuple(sorted(records, key=lambda item: (item.observed_at, item.condition_id)))
    first = ordered[0]
    feature_names, feature_set_version = _feature_schema(first)
    rows = tuple(
        _feature_row(record, feature_names, feature_set_version) for record in ordered
    )
    labels = tuple(record.outcome_up for record in ordered)
    observed_up = sum(1 for label in labels if label)
    observed_down = len(labels) - observed_up
    if observed_up == 0 or observed_down == 0:
        raise ValueError("DEGENERATE_MODEL_SINGLE_CLASS")
    if all(
        len({row[index] for row in rows}) <= 1
        for index in range(len(feature_names))
    ):
        raise ValueError("DEGENERATE_MODEL_NEAR_ZERO_VARIANCE")

    # Chronological 80/20 split for out-of-sample reliability calibration when sample allows
    split_idx = int(len(ordered) * 0.8)
    use_oos_split = (
        len(ordered) >= 20
        and split_idx >= 10
        and len(ordered) - split_idx >= 4
        and _has_both_classes(labels[:split_idx])
        and _has_both_classes(labels[split_idx:])
        and any(
            len({row[idx] for row in rows[:split_idx]}) > 1
            for idx in range(len(feature_names))
        )
    )
    if use_oos_split:
        train_rows = rows[:split_idx]
        train_labels = labels[:split_idx]
        cal_rows = rows[split_idx:]
        cal_labels = labels[split_idx:]
    else:
        train_rows = rows
        train_labels = labels
        cal_rows = rows
        cal_labels = labels

    coefficients, intercept = _fit_l2_coefficients(train_rows, train_labels)
    raw_cal_probs = tuple(_predict_raw_float(row, coefficients, intercept) for row in cal_rows)
    bins = _build_monotonic_reliability_bins(raw_cal_probs, cal_labels)

    artifact = LogisticArtifact(
        model_version=f"{PAPER_TRAINED_MODEL_VERSION_PREFIX}:{bucket.asset.value}:{bucket.horizon.value}",
        feature_set_version=feature_set_version,
        feature_names=feature_names,
        coefficients=coefficients,
        intercept=intercept,
        schema_hash=feature_schema_hash(feature_names),
    )
    latest_observed_at = max(item.observed_at for item in ordered)
    calibrator = ReliabilityCalibrator(
        asset=bucket.asset,
        horizon=bucket.horizon,
        calibration_version=(
            f"{PAPER_TRAINED_CALIBRATION_VERSION_PREFIX}:"
            f"{bucket.asset.value}:{bucket.horizon.value}"
        ),
        bins=bins,
        trained_through=latest_observed_at,
    )
    return artifact, calibrator


def _feature_schema(record: DirectionalTrainingRecord) -> tuple[tuple[str, ...], str]:
    feature_vector = record.payload.get("feature_vector")
    if not isinstance(feature_vector, dict):
        raise ValueError("MODEL_ARTIFACT_INVALID")
    feature_set_version = feature_vector.get("feature_set_version")
    features = feature_vector.get("features")
    if not isinstance(feature_set_version, str) or not feature_set_version:
        raise ValueError("MODEL_ARTIFACT_INVALID")
    if not isinstance(features, list) or not features:
        raise ValueError("MODEL_ARTIFACT_INVALID")
    names = tuple(str(item.get("name")) for item in features if isinstance(item, dict))
    if len(names) != len(features):
        raise ValueError("MODEL_ARTIFACT_INVALID")
    feature_schema_hash(names)
    return names, feature_set_version


def _feature_row(
    record: DirectionalTrainingRecord,
    feature_names: tuple[str, ...],
    feature_set_version: str,
) -> tuple[float, ...]:
    names, version = _feature_schema(record)
    if version != feature_set_version:
        raise ValueError("FEATURE_SCHEMA_MISMATCH")
    if names != feature_names:
        raise ValueError("MODEL_ARTIFACT_INVALID")
    feature_vector = record.payload["feature_vector"]
    if not isinstance(feature_vector, dict):
        raise ValueError("MODEL_ARTIFACT_INVALID")
    features = feature_vector["features"]
    if not isinstance(features, list):
        raise ValueError("MODEL_ARTIFACT_INVALID")
    values = []
    for item in features:
        if not isinstance(item, dict) or item.get("value") is None:
            raise ValueError("MODEL_ARTIFACT_INVALID")
        numeric = float(Decimal(str(item["value"])))
        if not isfinite(numeric):
            raise ValueError("MODEL_ARTIFACT_INVALID")
        values.append(numeric)
    return tuple(values)


def _fit_l2_coefficients(
    rows: tuple[tuple[float, ...], ...],
    labels: tuple[bool, ...],
    *,
    iterations: int = 400,
    learning_rate: float = 0.1,
    l2_penalty: float = 0.05,
) -> tuple[tuple[Decimal, ...], Decimal]:
    """Fit L2 logistic regression on standardized features and fold scaling back into raw space."""

    width = len(rows[0])
    n_rows = len(rows)
    means: list[float] = []
    stds: list[float] = []
    for col in range(width):
        col_vals = [row[col] for row in rows]
        mean = sum(col_vals) / n_rows
        variance = sum((val - mean) ** 2 for val in col_vals) / n_rows
        std = sqrt(variance)
        means.append(mean)
        stds.append(std)

    scaled_rows = tuple(
        tuple(
            0.0 if stds[col] <= _NEAR_ZERO else (row[col] - means[col]) / stds[col]
            for col in range(width)
        )
        for row in rows
    )

    std_coefficients = [0.0] * width
    positive_rate = min(0.99, max(0.01, sum(1 for label in labels if label) / n_rows))
    std_intercept = log(positive_rate / (1.0 - positive_rate))
    inv_n = 1.0 / n_rows
    for _ in range(iterations):
        gradients = [0.0] * width
        intercept_gradient = 0.0
        for row, label in zip(scaled_rows, labels, strict=True):
            score = std_intercept + sum(
                coefficient * value
                for coefficient, value in zip(std_coefficients, row, strict=True)
            )
            probability = 1.0 / (1.0 + exp(-max(-40.0, min(40.0, score))))
            error = probability - float(label)
            intercept_gradient += error
            for index, value in enumerate(row):
                if stds[index] > _NEAR_ZERO:
                    gradients[index] += error * value
        std_intercept -= learning_rate * intercept_gradient * inv_n
        for index in range(width):
            if stds[index] > _NEAR_ZERO:
                std_coefficients[index] -= learning_rate * (
                    gradients[index] * inv_n + l2_penalty * std_coefficients[index]
                )

    # Fold z-score standardization analytically back into raw feature coordinates
    raw_coefficients: list[float] = []
    raw_intercept = std_intercept
    for index in range(width):
        if stds[index] <= _NEAR_ZERO:
            raw_coefficients.append(0.0)
        else:
            raw_coef = std_coefficients[index] / stds[index]
            raw_coefficients.append(raw_coef)
            raw_intercept -= raw_coef * means[index]

    return (
        tuple(Decimal(f"{coefficient:.10f}") for coefficient in raw_coefficients),
        Decimal(f"{raw_intercept:.10f}"),
    )


def _predict_raw_float(
    row: tuple[float, ...],
    coefficients: tuple[Decimal, ...],
    intercept: Decimal,
) -> float:
    score = float(intercept) + sum(
        float(coef) * val for coef, val in zip(coefficients, row, strict=True)
    )
    return 1.0 / (1.0 + exp(-max(-40.0, min(40.0, score))))


def _build_monotonic_reliability_bins(
    raw_probs: tuple[float, ...],
    labels: tuple[bool, ...],
) -> tuple[CalibrationBin, ...]:
    """Build multi-bin contiguous equal-mass reliability bins with Laplace + PAVA smoothing."""

    pairs = sorted(zip(raw_probs, labels, strict=True), key=lambda item: item[0])
    total = len(pairs)
    target_bins = min(5, max(2, total // 8))
    chunks: list[list[tuple[float, bool]]] = []
    for idx in range(target_bins):
        start = (idx * total) // target_bins
        end = ((idx + 1) * total) // target_bins
        if end > start:
            chunks.append(pairs[start:end])

    # Derive strictly increasing split boundaries inside (0, 1) without splitting tied raw probs
    boundaries: list[Decimal] = [_ZERO]
    merged_chunks: list[list[tuple[float, bool]]] = []
    for chunk in chunks:
        if not merged_chunks:
            merged_chunks.append(list(chunk))
            continue
        prev_max = merged_chunks[-1][-1][0]
        curr_min = chunk[0][0]
        if curr_min <= prev_max + 1e-9:
            merged_chunks[-1].extend(chunk)
        else:
            midpoint = Decimal(f"{0.5 * (prev_max + curr_min):.8f}")
            if boundaries[-1] < midpoint < _ONE:
                boundaries.append(midpoint)
                merged_chunks.append(list(chunk))
            else:
                merged_chunks[-1].extend(chunk)
    boundaries.append(_ONE)

    # Laplace-smoothed empirical rates per bin, then PAVA monotonic projection
    raw_rates = [
        (sum(1 for _, outcome in chunk if outcome) + 1.0) / (len(chunk) + 2.0)
        for chunk in merged_chunks
    ]
    weights = [len(chunk) for chunk in merged_chunks]
    monotonic_rates = _pava_non_decreasing(raw_rates, weights)

    bins: list[CalibrationBin] = []
    for idx, chunk in enumerate(merged_chunks):
        cal_p = _clamp(
            Decimal(f"{monotonic_rates[idx]:.6f}"),
            _MIN_PROBABILITY,
            _MAX_PROBABILITY,
        )
        bins.append(
            CalibrationBin(
                lower=boundaries[idx],
                upper=boundaries[idx + 1],
                calibrated_p_up=cal_p,
                sample_count=len(chunk),
            )
        )
    return tuple(bins)


def _pava_non_decreasing(values: list[float], weights: list[int]) -> list[float]:
    blocks: list[tuple[float, int, int]] = []  # (weighted_sum, weight_sum, count_of_bins)
    for val, weight in zip(values, weights, strict=True):
        blocks.append((val * weight, weight, 1))
        while len(blocks) >= 2:
            prev_sum, prev_w, prev_c = blocks[-2]
            curr_sum, curr_w, curr_c = blocks[-1]
            if prev_sum / prev_w <= curr_sum / curr_w:
                break
            blocks.pop()
            blocks[-1] = (prev_sum + curr_sum, prev_w + curr_w, prev_c + curr_c)
    result: list[float] = []
    for total_sum, total_w, count in blocks:
        avg = total_sum / total_w
        result.extend([avg] * count)
    return result


def _has_both_classes(labels: tuple[bool, ...]) -> bool:
    ups = sum(1 for item in labels if item)
    return 0 < ups < len(labels)


def _clamp(value: Decimal, lower: Decimal, upper: Decimal) -> Decimal:
    return max(lower, min(upper, value))
