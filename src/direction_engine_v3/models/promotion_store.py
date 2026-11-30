"""Fail-closed, SHA-256-verified PAPER model promotion store.

Stores auditable per-bucket promotion records on disk and cross-verifies every
promotion against the live SHA-256 checksum of the loaded runtime artifact.
Never grants LIVE execution authority (real_order_submission is always False).
"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Final

from direction_engine_v3.domain import Asset, Horizon
from direction_engine_v3.domain._validation import require_text, require_utc
from direction_engine_v3.market_data import MarketBucket
from direction_engine_v3.models.governance import (
    ModelExecutionPermission,
    ModelGovernanceDecision,
    ModelGovernanceState,
)
from direction_engine_v3.models.paper_runtime import PAPER_RESEARCH_BASELINE_MODEL_VERSION
from direction_engine_v3.models.registry import TwelveBucketRegistry

MODEL_PROMOTION_STORE_SCHEMA: Final = "MODEL_PROMOTION_STORE_V1"
_HEX_CHARS: Final = frozenset("0123456789abcdefABCDEF")


@dataclass(frozen=True, slots=True)
class ModelPromotionRecord:
    """Immutable audit record authorizing or quarantining one bucket's model."""

    promotion_id: str
    asset: Asset
    horizon: Horizon
    model_id: str
    artifact_checksum: str
    artifact_path: str
    state: ModelGovernanceState
    execution_permission: ModelExecutionPermission
    promoted_at: datetime
    promoted_by: str
    go_verdict: str
    reason: str

    def __post_init__(self) -> None:
        require_text("promotion_id", self.promotion_id)
        require_text("model_id", self.model_id)
        require_text("artifact_checksum", self.artifact_checksum)
        require_text("artifact_path", self.artifact_path)
        require_text("promoted_by", self.promoted_by)
        require_text("go_verdict", self.go_verdict)
        require_text("reason", self.reason)
        require_utc("promoted_at", self.promoted_at)
        if not isinstance(self.asset, Asset):
            raise TypeError("asset must be Asset")
        if not isinstance(self.horizon, Horizon):
            raise TypeError("horizon must be Horizon")
        if not isinstance(self.state, ModelGovernanceState):
            raise TypeError("state must be ModelGovernanceState")
        if not isinstance(self.execution_permission, ModelExecutionPermission):
            raise TypeError("execution_permission must be ModelExecutionPermission")
        if self.model_id == PAPER_RESEARCH_BASELINE_MODEL_VERSION:
            raise ValueError("PAPER_RESEARCH_BASELINE_CANNOT_BE_PROMOTED")
        if len(self.artifact_checksum) != 64 or any(
            ch not in _HEX_CHARS for ch in self.artifact_checksum
        ):
            raise ValueError("INVALID_ARTIFACT_CHECKSUM")
        if self.execution_permission in {
            ModelExecutionPermission.LIMITED_PAPER,
            ModelExecutionPermission.PAPER,
        }:
            if self.go_verdict != "GO":
                raise ValueError("PAPER_PROMOTION_REQUIRES_GO_VERDICT")
            if self.state not in {
                ModelGovernanceState.LIMITED_PAPER,
                ModelGovernanceState.PAPER_PROMOTED,
            }:
                raise ValueError("GOVERNANCE_STATE_PERMISSION_MISMATCH")

    @property
    def bucket(self) -> MarketBucket:
        return MarketBucket(self.asset, self.horizon)

    @property
    def bucket_key(self) -> str:
        return f"{self.asset.value}-{self.horizon.value}"

    def as_dict(self) -> dict[str, object]:
        return {
            "promotion_id": self.promotion_id,
            "asset": self.asset.value,
            "horizon": self.horizon.value,
            "model_id": self.model_id,
            "artifact_checksum": self.artifact_checksum,
            "artifact_path": self.artifact_path,
            "state": self.state.value,
            "execution_permission": self.execution_permission.value,
            "promoted_at": self.promoted_at.isoformat(),
            "promoted_by": self.promoted_by,
            "go_verdict": self.go_verdict,
            "reason": self.reason,
            "real_order_submission": False,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, object]) -> ModelPromotionRecord:
        if payload.get("real_order_submission") is True:
            raise ValueError("REAL_ORDER_SUBMISSION_FORBIDDEN")
        promoted_at = datetime.fromisoformat(str(payload["promoted_at"]))
        if promoted_at.tzinfo is None:
            promoted_at = promoted_at.replace(tzinfo=UTC)
        return cls(
            promotion_id=str(payload["promotion_id"]),
            asset=Asset(str(payload["asset"])),
            horizon=Horizon(str(payload["horizon"])),
            model_id=str(payload["model_id"]),
            artifact_checksum=str(payload["artifact_checksum"]),
            artifact_path=str(payload["artifact_path"]),
            state=ModelGovernanceState(str(payload["state"])),
            execution_permission=ModelExecutionPermission(
                str(payload["execution_permission"])
            ),
            promoted_at=promoted_at,
            promoted_by=str(payload["promoted_by"]),
            go_verdict=str(payload["go_verdict"]),
            reason=str(payload["reason"]),
        )


def load_promotion_records(store_path: Path) -> tuple[ModelPromotionRecord, ...]:
    """Read and strictly validate promotion records from disk."""

    if not store_path.exists():
        return ()
    raw = json.loads(store_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("PROMOTION_STORE_NOT_OBJECT")
    if raw.get("schema_version") != MODEL_PROMOTION_STORE_SCHEMA:
        raise ValueError("PROMOTION_STORE_SCHEMA_MISMATCH")
    if raw.get("real_order_submission") is True:
        raise ValueError("REAL_ORDER_SUBMISSION_FORBIDDEN")
    entries = raw.get("promotions")
    if not isinstance(entries, dict):
        raise ValueError("PROMOTION_STORE_INVALID_ENTRIES")
    records: list[ModelPromotionRecord] = []
    for key, value in sorted(entries.items()):
        if not isinstance(value, dict):
            raise ValueError(f"PROMOTION_ENTRY_INVALID:{key}")
        record = ModelPromotionRecord.from_dict(value)
        if record.bucket_key != key:
            raise ValueError(f"PROMOTION_BUCKET_KEY_MISMATCH:{key}")
        records.append(record)
    return tuple(records)


def load_promoted_models(
    store_path: Path | None,
    *,
    registry: TwelveBucketRegistry,
) -> dict[tuple[MarketBucket, str], ModelGovernanceDecision]:
    """Cross-verify persisted promotions against loaded registry artifacts (fail-closed)."""

    if store_path is None or not store_path.exists():
        return {}
    try:
        records = load_promotion_records(store_path)
    except Exception:
        return {}

    decisions: dict[tuple[MarketBucket, str], ModelGovernanceDecision] = {}
    for record in records:
        bucket = record.bucket
        key = (bucket, record.model_id)
        if record.state in {ModelGovernanceState.QUARANTINED, ModelGovernanceState.RETIRED}:
            decisions[key] = ModelGovernanceDecision(
                bucket=bucket,
                state=record.state,
                execution_permission=ModelExecutionPermission.NONE,
                reason=record.reason,
                model_version=record.model_id,
                promotion_id=record.promotion_id,
                artifact_checksum=record.artifact_checksum,
                promoted_at=record.promoted_at,
            )
            continue
        if record.execution_permission not in {
            ModelExecutionPermission.LIMITED_PAPER,
            ModelExecutionPermission.PAPER,
        }:
            decisions[key] = ModelGovernanceDecision(
                bucket=bucket,
                state=record.state,
                execution_permission=record.execution_permission,
                reason=record.reason,
                model_version=record.model_id,
                promotion_id=record.promotion_id,
                artifact_checksum=record.artifact_checksum,
                promoted_at=record.promoted_at,
            )
            continue

        bucket_state = registry.state_for(bucket)
        v2 = bucket_state.v2_artifact
        if v2 is None:
            decisions[key] = ModelGovernanceDecision(
                bucket=bucket,
                state=ModelGovernanceState.QUARANTINED,
                execution_permission=ModelExecutionPermission.NONE,
                reason="PROMOTED_ARTIFACT_UNAVAILABLE",
                model_version=record.model_id,
                promotion_id=record.promotion_id,
                artifact_checksum=record.artifact_checksum,
                promoted_at=record.promoted_at,
            )
            continue
        if (
            v2.model_id != record.model_id
            or v2.artifact_checksum != record.artifact_checksum
            or v2.go_verdict != "GO"
        ):
            decisions[key] = ModelGovernanceDecision(
                bucket=bucket,
                state=ModelGovernanceState.QUARANTINED,
                execution_permission=ModelExecutionPermission.NONE,
                reason="PROMOTION_CHECKSUM_MISMATCH",
                model_version=v2.model_id,
                promotion_id=record.promotion_id,
                artifact_checksum=record.artifact_checksum,
                promoted_at=record.promoted_at,
            )
            # Also block under the loaded v2.model_id if model_id changed on disk
            decisions[(bucket, v2.model_id)] = decisions[key]
            continue

        decisions[key] = ModelGovernanceDecision(
            bucket=bucket,
            state=record.state,
            execution_permission=record.execution_permission,
            reason="PROMOTED_MODEL_AUTHORIZED",
            model_version=record.model_id,
            promotion_id=record.promotion_id,
            artifact_checksum=record.artifact_checksum,
            promoted_at=record.promoted_at,
        )
    return decisions


def save_promotion_record(store_path: Path, record: ModelPromotionRecord) -> None:
    """Atomically upsert a single bucket's promotion record."""

    existing: dict[str, ModelPromotionRecord] = {}
    if store_path.exists():
        for item in load_promotion_records(store_path):
            existing[item.bucket_key] = item
    existing[record.bucket_key] = record
    _write_store_atomic(store_path, existing)


def revoke_bucket_promotion(
    store_path: Path,
    bucket: MarketBucket,
    *,
    operator: str,
    reason: str = "OPERATOR_REVOKED",
    revoked_at: datetime | None = None,
) -> ModelPromotionRecord | None:
    """Revoke (retire) an active bucket promotion atomically."""

    if not store_path.exists():
        return None
    existing = {item.bucket_key: item for item in load_promotion_records(store_path)}
    key = f"{bucket.asset.value}-{bucket.horizon.value}"
    current = existing.get(key)
    if current is None:
        return None
    updated = ModelPromotionRecord(
        promotion_id=current.promotion_id,
        asset=current.asset,
        horizon=current.horizon,
        model_id=current.model_id,
        artifact_checksum=current.artifact_checksum,
        artifact_path=current.artifact_path,
        state=ModelGovernanceState.RETIRED,
        execution_permission=ModelExecutionPermission.NONE,
        promoted_at=revoked_at or datetime.now(UTC),
        promoted_by=operator,
        go_verdict=current.go_verdict,
        reason=reason,
    )
    existing[key] = updated
    _write_store_atomic(store_path, existing)
    return updated


def _write_store_atomic(
    store_path: Path, records: Mapping[str, ModelPromotionRecord]
) -> None:
    store_path.parent.mkdir(parents=True, exist_ok=True)
    payload: dict[str, object] = {
        "schema_version": MODEL_PROMOTION_STORE_SCHEMA,
        "updated_at": datetime.now(UTC).isoformat(),
        "real_order_submission": False,
        "promotions": {key: rec.as_dict() for key, rec in sorted(records.items())},
    }
    tmp_path = store_path.with_suffix(f"{store_path.suffix}.tmp")
    tmp_path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp_path, store_path)
