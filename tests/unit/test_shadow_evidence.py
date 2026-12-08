from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from direction_engine_v3.domain import Asset, Horizon
from direction_engine_v3.market_data import SUPPORTED_MARKET_BUCKETS, MarketBucket
from direction_engine_v3.shadow import (
    AWSIdentityEvidence,
    BucketEvidence,
    EvidenceFingerprint,
    EvidenceWindow,
    PromotionState,
    ShadowSummary,
    StructuralEvidence,
    build_shadow_summary,
)
from direction_engine_v3.shadow.daemon import (
    DEFAULT_SHADOW_EVIDENCE_RETENTION_HOURS,
    _resolve_shadow_retention_hours,
)
from direction_engine_v3.shadow.storage import (
    ShadowStorageUnavailable,
    SQLiteShadowRepository,
)


def _fingerprint() -> EvidenceFingerprint:
    return EvidenceFingerprint(
        code_commit="abc123",
        strategy_version="strategy",
        model_version="model",
        calibration_version="calibration",
        feature_schema_version="features",
        risk_policy_version="risk",
        router_policy_version="router",
        execution_policy_version="execution",
        config_hash="config",
        artifact_hashes=(("artifact", "hash"),),
    )


def _window() -> EvidenceWindow:
    now = datetime(2026, 1, 1, tzinfo=UTC)
    return EvidenceWindow(
        "window-1",
        now,
        _fingerprint(),
        AWSIdentityEvidence("605618941421", "605618941421", "arn:aws:iam::605618941421:root", now),
    )


def test_aws_root_identity_records_security_debt() -> None:
    identity = _window().aws_identity

    assert identity.is_root is True
    assert identity.security_debt == "AWS_ROOT_PROFILE_SECURITY_DEBT"


def test_fingerprint_hash_changes_after_material_config_change() -> None:
    original = _fingerprint()
    changed = EvidenceFingerprint(
        code_commit=original.code_commit,
        strategy_version=original.strategy_version,
        model_version=original.model_version,
        calibration_version=original.calibration_version,
        feature_schema_version=original.feature_schema_version,
        risk_policy_version=original.risk_policy_version,
        router_policy_version=original.router_policy_version,
        execution_policy_version=original.execution_policy_version,
        config_hash="changed",
        artifact_hashes=original.artifact_hashes,
    )

    assert original.fingerprint_hash != changed.fingerprint_hash


def test_bucket_evidence_reports_zero_trade_bucket_and_sample_gate() -> None:
    bucket = BucketEvidence(MarketBucket(Asset.BTC, Horizon.FIVE_MINUTES))

    payload = bucket.as_dict()

    assert payload["paper_trade_count"] == 0
    assert payload["promotion_state"] == PromotionState.INSUFFICIENT_SAMPLE.value


def test_bucket_requires_official_verified_settlement_for_metrics() -> None:
    bucket = BucketEvidence(
        MarketBucket(Asset.ETH, Horizon.FIFTEEN_MINUTES),
        forecast_count=2,
        verified_resolved_count=1,
        unresolved_count=1,
        brier_sum=Decimal("0.25"),
        log_loss_sum=Decimal("0.70"),
    )

    payload = bucket.as_dict()

    assert payload["brier"] == "0.25"
    assert payload["unresolved_count"] == 1


def test_structural_evidence_sample_gate_and_residual_block() -> None:
    insufficient = StructuralEvidence(executable_opportunities=49)
    blocked = StructuralEvidence(executable_opportunities=50, residual_exposure_count=1)

    assert insufficient.promotion_state is PromotionState.INSUFFICIENT_SAMPLE
    assert blocked.promotion_state is PromotionState.BLOCKED_EXECUTION_QUALITY


def test_shadow_summary_requires_all_twelve_buckets_and_live_disabled() -> None:
    summary = build_shadow_summary(evidence_window=_window(), generated_at=_window().started_at)

    assert len(summary.buckets) == 12
    assert {item.bucket for item in summary.buckets} == set(SUPPORTED_MARKET_BUCKETS)
    assert summary.live_trading_enabled is False
    assert summary.live_auto_arm is False
    assert summary.real_order_submission is False

    with pytest.raises(ValueError, match="enabled LIVE"):
        ShadowSummary(
            generated_at=_window().started_at,
            evidence_window=_window(),
            buckets=summary.buckets,
            structural=StructuralEvidence(),
            live_trading_enabled=True,
            live_auto_arm=False,
            real_order_submission=False,
            status="bad",
        )


def test_shadow_repository_prunes_old_events_preserving_windows_and_latest_sentinels(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "shadow_evidence.sqlite3"
    repo = SQLiteShadowRepository(db_path)
    repo.initialize()

    now = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
    old_ts = now - timedelta(hours=30)
    older_ts = now - timedelta(hours=36)
    recent_ts = now - timedelta(hours=2)

    repo.save_window_once(window_id="win-old", payload={"kind": "window"}, started_at=older_ts)
    for idx in range(5):
        repo.append_event(
            event_id=f"pipe-old-{idx}",
            window_id="win-old",
            event_type="MARKET_DATA_PIPELINE",
            bucket_key="BTC-5m",
            payload={"i": idx},
            observed_at=older_ts + timedelta(seconds=idx),
        )
    repo.append_event(
        event_id="pipe-recent",
        window_id="win-old",
        event_type="MARKET_DATA_PIPELINE",
        bucket_key="BTC-5m",
        payload={"recent": True},
        observed_at=recent_ts,
    )
    # Two old REAL_SHADOW_CYCLE rows and two old PAPER_SETTLEMENT_SCAN rows:
    # Only the older ones should be deleted; the single latest of each MUST survive!
    repo.append_event(
        event_id="cycle-older",
        window_id="win-old",
        event_type="REAL_SHADOW_CYCLE",
        bucket_key=None,
        payload={"seq": 1},
        observed_at=older_ts,
    )
    repo.append_event(
        event_id="cycle-latest-old",
        window_id="win-old",
        event_type="REAL_SHADOW_CYCLE",
        bucket_key=None,
        payload={"seq": 2},
        observed_at=old_ts,
    )
    repo.append_event(
        event_id="settle-older",
        window_id="win-old",
        event_type="PAPER_SETTLEMENT_SCAN",
        bucket_key=None,
        payload={"seq": 1},
        observed_at=older_ts,
    )
    repo.append_event(
        event_id="settle-latest-old",
        window_id="win-old",
        event_type="PAPER_SETTLEMENT_SCAN",
        bucket_key=None,
        payload={"seq": 2},
        observed_at=old_ts,
    )

    cutoff = now - timedelta(hours=24)
    # Bounded batch check: batch_size=2, max_batches=2 deletes at most 4 rows
    deleted_first = repo.prune_old_events(older_than=cutoff, batch_size=2, max_batches=2)
    assert deleted_first == 4
    # Second pass finishes the remaining 3 eligible old rows (5 pipe + 1 cycle + 1 settle = 7 total)
    deleted_second = repo.prune_old_events(older_than=cutoff, batch_size=2, max_batches=5)
    assert deleted_second == 3
    # Third pass deletes 0
    assert repo.prune_old_events(older_than=cutoff, batch_size=2, max_batches=2) == 0

    # Window row untouched
    assert repo.window_exists("win-old") is True
    # Counts: 1 recent pipeline + 1 preserved latest cycle + 1 preserved latest settlement
    assert repo.event_counts() == {
        "MARKET_DATA_PIPELINE": 1,
        "PAPER_SETTLEMENT_SCAN": 1,
        "REAL_SHADOW_CYCLE": 1,
    }
    assert repo.latest_events(event_type="REAL_SHADOW_CYCLE", limit=5)[0]["event_id"] == (
        "cycle-latest-old"
    )
    assert repo.latest_events(event_type="PAPER_SETTLEMENT_SCAN", limit=5)[0]["event_id"] == (
        "settle-latest-old"
    )

    ro_repo = SQLiteShadowRepository(db_path, read_only=True)
    with pytest.raises(ShadowStorageUnavailable, match="read-only"):
        ro_repo.prune_old_events(older_than=cutoff)


def test_resolve_shadow_retention_hours_env_parsing() -> None:
    assert _resolve_shadow_retention_hours({}) == DEFAULT_SHADOW_EVIDENCE_RETENTION_HOURS
    assert _resolve_shadow_retention_hours({"SHADOW_EVIDENCE_RETENTION_HOURS": ""}) == (
        DEFAULT_SHADOW_EVIDENCE_RETENTION_HOURS
    )
    assert _resolve_shadow_retention_hours({"SHADOW_EVIDENCE_RETENTION_HOURS": "48"}) == 48.0
    assert _resolve_shadow_retention_hours({"SHADOW_EVIDENCE_RETENTION_HOURS": "0"}) is None
    with pytest.raises(ValueError, match="SHADOW_EVIDENCE_RETENTION_HOURS"):
        _resolve_shadow_retention_hours({"SHADOW_EVIDENCE_RETENTION_HOURS": "-5"})
    with pytest.raises(ValueError, match="SHADOW_EVIDENCE_RETENTION_HOURS"):
        _resolve_shadow_retention_hours({"SHADOW_EVIDENCE_RETENTION_HOURS": "not-a-number"})
