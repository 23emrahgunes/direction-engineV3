"""Auditable PAPER-only model promotion CLI for verified FIVE_MIN_MODEL_ARTIFACT_V2 models.

Supports promoting GO-verified SHA-256 artifacts to LIMITED_PAPER or PAPER,
recording SHADOW_CANDIDATE entries, revoking active promotions, and auditing
the promotion store. Never enables LIVE trading (real_order_submission is always False).
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from direction_engine_v3.domain import Asset, Horizon
from direction_engine_v3.market_data import MarketBucket
from direction_engine_v3.models import (
    ModelExecutionPermission,
    ModelGovernanceState,
    ModelPromotionRecord,
    load_promotion_records,
    load_verified_5m_artifact,
    revoke_bucket_promotion,
    save_promotion_record,
)


def run_cli(
    *,
    action: str,
    store_path: Path,
    artifact_path: Path | None,
    asset: str | None,
    operator: str,
    reason: str,
) -> dict[str, object]:
    now = datetime.now(UTC)
    if action == "status":
        records = load_promotion_records(store_path)
        return {
            "status": "PROMOTION_STORE_STATUS",
            "store_path": str(store_path),
            "record_count": len(records),
            "promotions": [rec.as_dict() for rec in records],
            "real_order_submission": False,
        }

    if action == "revoke":
        if not asset:
            raise ValueError("--asset is required for revoke")
        bucket = MarketBucket(Asset(asset.strip().upper()), Horizon.FIVE_MINUTES)
        revoked = revoke_bucket_promotion(
            store_path,
            bucket,
            operator=operator,
            reason=reason or "OPERATOR_REVOKED",
            revoked_at=now,
        )
        return {
            "status": "PROMOTION_REVOKED" if revoked is not None else "NO_ACTIVE_PROMOTION",
            "store_path": str(store_path),
            "bucket": f"{bucket.asset.value}-{bucket.horizon.value}",
            "record": None if revoked is None else revoked.as_dict(),
            "real_order_submission": False,
        }

    if artifact_path is None:
        raise ValueError("--artifact is required for promotion actions")
    artifact = load_verified_5m_artifact(artifact_path)

    if action == "promote-limited-paper":
        state = ModelGovernanceState.LIMITED_PAPER
        permission = ModelExecutionPermission.LIMITED_PAPER
        default_reason = "OPERATOR_PROMOTED_LIMITED_PAPER"
    elif action == "promote-paper":
        state = ModelGovernanceState.PAPER_PROMOTED
        permission = ModelExecutionPermission.PAPER
        default_reason = "OPERATOR_PROMOTED_PAPER"
    elif action == "shadow-only":
        state = ModelGovernanceState.SHADOW_CANDIDATE
        permission = ModelExecutionPermission.NONE
        default_reason = "OPERATOR_SHADOW_ONLY"
    else:
        raise ValueError(f"unsupported action: {action}")

    promotion_id = (
        f"promo:{artifact.asset.value.lower()}:5m:{artifact.artifact_checksum[:12]}:"
        f"{int(now.timestamp())}"
    )
    record = ModelPromotionRecord(
        promotion_id=promotion_id,
        asset=artifact.asset,
        horizon=artifact.horizon,
        model_id=artifact.model_id,
        artifact_checksum=artifact.artifact_checksum,
        artifact_path=str(artifact_path.resolve()),
        state=state,
        execution_permission=permission,
        promoted_at=now,
        promoted_by=operator,
        go_verdict=artifact.go_verdict,
        reason=reason or default_reason,
    )
    save_promotion_record(store_path, record)
    return {
        "status": "PROMOTION_RECORDED",
        "store_path": str(store_path),
        "record": record.as_dict(),
        "real_order_submission": False,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--action",
        required=True,
        choices=("promote-limited-paper", "promote-paper", "shadow-only", "revoke", "status"),
        help="Promotion store action",
    )
    parser.add_argument(
        "--store",
        type=Path,
        default=Path("runtime/model_artifacts/promotions.json"),
        help="Path to promotions.json",
    )
    parser.add_argument(
        "--artifact",
        type=Path,
        default=None,
        help="Path to SHA-256 verified *_5m_v2_artifact.json (required for promote/shadow-only)",
    )
    parser.add_argument(
        "--asset",
        default=None,
        choices=("BTC", "ETH", "SOL", "XRP"),
        help="Target 5m asset (required for revoke)",
    )
    parser.add_argument(
        "--operator",
        default="operator",
        help="Operator identifier stored in the promotion audit record",
    )
    parser.add_argument(
        "--reason",
        default="",
        help="Optional human-readable audit reason",
    )
    args = parser.parse_args()
    result = run_cli(
        action=args.action,
        store_path=args.store,
        artifact_path=args.artifact,
        asset=args.asset,
        operator=args.operator,
        reason=args.reason,
    )
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
