"""Stage 3 unit & integration tests: v2 runtime registry, paper_runtime fix, and promotion store."""

from __future__ import annotations

import importlib.util
import inspect
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from direction_engine_v3.domain import (
    Asset,
    FeatureValue,
    FeatureVector,
    Horizon,
)
from direction_engine_v3.evaluation import load_5m_model_artifact
from direction_engine_v3.features import DIRECTIONAL_FEATURE_SCHEMA_V2
from direction_engine_v3.market_data import MarketBucket
from direction_engine_v3.models import (
    FIVE_MIN_ARTIFACT_SCHEMA_VERSION,
    PAPER_RESEARCH_BASELINE_MODEL_VERSION,
    ModelExecutionPermission,
    ModelGovernanceState,
    ModelNotReadyError,
    ModelPromotionRecord,
    ShadowBucketModelStatus,
    ShadowModelState,
    artifact_v2,
    compute_v2_artifact_checksum,
    directional_paper_governance_decision,
    load_paper_registry_from_corpus,
    load_promoted_models,
    load_verified_5m_artifact,
    promotion_store,
    revoke_bucket_promotion,
    save_promotion_record,
)
from direction_engine_v3.shadow.daemon import (
    ShadowDaemon,
    ShadowMarketState,
    new_evidence_window,
)
from direction_engine_v3.shadow.storage import SQLiteShadowRepository
from direction_engine_v3.storage import (
    SQLiteDirectionalCorpusRepository,
    SQLitePaperRepository,
)

NOW = datetime(2026, 7, 1, 12, 0, tzinfo=UTC)
TRAINED_THROUGH = datetime(2026, 7, 1, 11, 0, tzinfo=UTC)


def _make_v2_artifact_payload(
    *,
    asset: Asset = Asset.BTC,
    family: str = "RESIDUAL_LOGISTIC_ON_PHI",
    go_verdict: str = "GO",
    intercept: float = 0.05,
    platt: dict[str, float] | None = None,
) -> dict[str, object]:
    feature_names = ["ptb_normalized_distance", "trade_imbalance_30s", "book_imbalance_l5"]
    payload: dict[str, object] = {
        "artifact_schema_version": FIVE_MIN_ARTIFACT_SCHEMA_VERSION,
        "model_id": f"FIVE_MIN_{asset.value}_60S_{family}",
        "asset": asset.value,
        "horizon": Horizon.FIVE_MINUTES.value,
        "feature_schema_version": DIRECTIONAL_FEATURE_SCHEMA_V2,
        "selected_checkpoint": 60,
        "selected_regularization": "strong",
        "l2_penalty": 0.3,
        "dataset": {
            "asset": asset.value,
            "horizon": "5m",
            "unique_conditions": 180,
            "latest": TRAINED_THROUGH.isoformat(),
            "checkpoint_counts": {"60": 180},
        },
        "model": {
            "family": family,
            "feature_names": feature_names,
            "coefficients": [0.8, 0.6, 0.4],
            "intercept": intercept,
            "phi_weight": 1.1 if family == "RESIDUAL_LOGISTIC_ON_PHI" else None,
            "scaler": {
                "means": [0.0, 0.0, 0.0],
                "scales": [0.002, 0.5, 0.5],
            },
            "platt_calibrator": (
                platt if platt is not None else {"coefficient": 1.05, "intercept": -0.02}
            ),
        },
        "decision_policy": {
            "min_net_edge": 0.03,
            "uncertainty_buffer": 0.01,
            "selection_rule": "argmax_two_sided_net_edge_with_abstain",
        },
        "benchmarks": {},
        "go_no_go": {
            "verdict": go_verdict,
            "marker": f"FIVE_MIN_{asset.value}_{go_verdict}",
            "failed_gates": [] if go_verdict == "GO" else ["CALIBRATION_ECE_TOO_HIGH"],
            "gate_table": [],
        },
        "artifact_status": "RESEARCH_ONLY",
        "execution_permission": "NONE",
        "real_order_submission": False,
    }
    payload["artifact_checksum"] = compute_v2_artifact_checksum(payload)
    return payload


def _make_v2_feature_vector(
    *,
    asset: Asset = Asset.BTC,
    horizon: Horizon = Horizon.FIVE_MINUTES,
    ptb_dist: str = "0.0025",
    trade_imb: str = "0.60",
    book_imb: str = "0.50",
    phi_prob: str = "0.72",
    generated_at: datetime = NOW,
    schema_version: str = DIRECTIONAL_FEATURE_SCHEMA_V2,
    include_phi: bool = True,
) -> FeatureVector:
    values = [
        FeatureValue("ptb_normalized_distance", Decimal(ptb_dist), "EXT", generated_at),
        FeatureValue("trade_imbalance_30s", Decimal(trade_imb), "EXT", generated_at),
        FeatureValue("book_imbalance_l5", Decimal(book_imb), "EXT", generated_at),
        # Extra v2 feature to verify subset feature selection works cleanly
        FeatureValue("tte_fraction", Decimal("0.20"), "EXT", generated_at),
    ]
    if include_phi:
        values.append(
            FeatureValue("binary_fair_prob_normal", Decimal(phi_prob), "EXT", generated_at)
        )
    return FeatureVector(
        market_id=f"{asset.value.lower()}-5m-mkt",
        asset=asset,
        horizon=horizon,
        feature_set_version=schema_version,
        features=tuple(values),
        generated_at=generated_at,
    )


def test_stage3_models_have_no_forbidden_network_order_or_pickle_imports() -> None:
    source = "\n".join(
        inspect.getsource(mod).lower() for mod in (artifact_v2, promotion_store)
    )
    for forbidden in (
        "aiohttp",
        "requests",
        "socket",
        "submit_order",
        "place_order",
        "pickle",
        "joblib",
    ):
        assert forbidden not in source


def test_paper_runtime_standardizes_features_and_preserves_multibin_signal(
    tmp_path: Path,
) -> None:
    repo = SQLiteDirectionalCorpusRepository(tmp_path / "corpus.sqlite3")
    repo.initialize()
    base_ts = datetime(2026, 6, 1, 0, 0, tzinfo=UTC)
    extra_required = (
        ("tte_fraction", 0.20, 0.01),
        ("short_return", 0.0001, 0.00001),
        ("medium_return", 0.0002, 0.00001),
        ("momentum", 0.0001, 0.00001),
        ("realized_volatility", 0.0020, 0.0001),
        ("volatility_acceleration", 0.0001, 0.00001),
        ("trade_imbalance", 0.10, 0.01),
        ("external_book_imbalance", 0.10, 0.01),
        ("microprice_distance", 0.0001, 0.00001),
        ("signal_stability", 0.90, 0.01),
        ("flip_rate", 0.05, 0.005),
    )
    for idx in range(40):
        signal = -0.004 + 0.0002 * idx
        outcome_up = idx >= 20
        ts = base_ts + timedelta(minutes=5 * idx)
        feature_rows = [
            {
                "name": "ptb_normalized_distance",
                "value": f"{signal:.6f}",
                "source": "EXT",
                "source_ts": ts.isoformat(),
            },
            {
                "name": "regime_score",
                "value": f"{100.0 + (idx % 5) * 10.0:.2f}",
                "source": "EXT",
                "source_ts": ts.isoformat(),
            },
        ] + [
            {
                "name": fname,
                "value": f"{base + (idx % 4) * step:.6f}",
                "source": "EXT",
                "source_ts": ts.isoformat(),
            }
            for fname, base, step in extra_required
        ]
        repo.save_pre_outcome(
            record_id=f"rec-{idx:03d}",
            asset=Asset.BTC,
            horizon=Horizon.FIVE_MINUTES,
            condition_id=f"cond-{idx:03d}",
            observed_at=ts,
            payload={
                "feature_vector": {
                    "market_id": f"mkt-{idx:03d}",
                    "asset": "BTC",
                    "horizon": "5m",
                    "feature_set_version": "legacy-test-v1",
                    "generated_at": ts.isoformat(),
                    "features": feature_rows,
                },
                "price_to_beat": {
                    "condition_id": f"cond-{idx:03d}",
                    "persistence_id": f"ptb-{idx:03d}",
                    "value": "60000",
                },
            },
        )
        repo.attach_verified_outcome_once(
            record_id=f"rec-{idx:03d}",
            outcome={"settlement_source_kind": "OFFICIAL", "outcome_up": outcome_up},
            attached_at=ts + timedelta(minutes=5),
        )

    result = load_paper_registry_from_corpus(repo, minimum_samples=20)
    bucket = MarketBucket(Asset.BTC, Horizon.FIVE_MINUTES)
    state = result.registry.state_for(bucket)
    assert state.readiness.ready is True
    assert state.calibrator is not None
    # Single-bin constant base_rate bug is gone
    assert len(state.calibrator.bins) >= 2

    future_ts = base_ts + timedelta(days=2)
    extra_fv = tuple(
        FeatureValue(fname, Decimal(f"{base:.6f}"), "EXT", future_ts)
        for fname, base, _ in extra_required
    )
    low_vec = FeatureVector(
        "mkt-low",
        Asset.BTC,
        Horizon.FIVE_MINUTES,
        "legacy-test-v1",
        (
            FeatureValue("ptb_normalized_distance", Decimal("-0.004"), "EXT", future_ts),
            FeatureValue("regime_score", Decimal("120.0"), "EXT", future_ts),
            *extra_fv,
        ),
        future_ts,
    )
    high_vec = FeatureVector(
        "mkt-high",
        Asset.BTC,
        Horizon.FIVE_MINUTES,
        "legacy-test-v1",
        (
            FeatureValue("ptb_normalized_distance", Decimal("0.004"), "EXT", future_ts),
            FeatureValue("regime_score", Decimal("120.0"), "EXT", future_ts),
            *extra_fv,
        ),
        future_ts,
    )
    low_f = result.registry.forecast(low_vec, generated_at=future_ts)
    high_f = result.registry.forecast(high_vec, generated_at=future_ts)
    assert high_f.p_up > low_f.p_up
    assert high_f.p_up - low_f.p_up >= Decimal("0.20")


def test_v2_runtime_artifact_parity_registry_isolation_and_fail_closed(
    tmp_path: Path,
) -> None:
    art_dir = tmp_path / "artifacts"
    art_dir.mkdir()

    btc_payload = _make_v2_artifact_payload(
        asset=Asset.BTC, family="RESIDUAL_LOGISTIC_ON_PHI"
    )
    sol_payload = _make_v2_artifact_payload(asset=Asset.SOL, family="L2_LOGISTIC")
    btc_path = art_dir / "btc_5m_v2_artifact.json"
    sol_path = art_dir / "sol_5m_v2_artifact.json"
    btc_path.write_text(json.dumps(btc_payload, indent=2), encoding="utf-8")
    sol_path.write_text(json.dumps(sol_payload, indent=2), encoding="utf-8")

    # Tampered XRP artifact must be REJECTED fail-closed
    bad_xrp = _make_v2_artifact_payload(asset=Asset.XRP, family="L2_LOGISTIC")
    bad_xrp["model"]["intercept"] = 9.99  # type: ignore[index]
    (art_dir / "xrp_5m_v2_artifact.json").write_text(json.dumps(bad_xrp), encoding="utf-8")

    loaded = load_paper_registry_from_corpus(None, artifact_dir=art_dir)
    btc_bucket = MarketBucket(Asset.BTC, Horizon.FIVE_MINUTES)
    sol_bucket = MarketBucket(Asset.SOL, Horizon.FIVE_MINUTES)
    eth_bucket = MarketBucket(Asset.ETH, Horizon.FIVE_MINUTES)
    xrp_bucket = MarketBucket(Asset.XRP, Horizon.FIVE_MINUTES)

    assert loaded.report_for(btc_bucket).artifact_source == "FIVE_MIN_V2_ARTIFACT"
    assert loaded.report_for(btc_bucket).reason == "FIVE_MIN_V2_ARTIFACT_READY"
    assert loaded.report_for(sol_bucket).reason == "FIVE_MIN_V2_ARTIFACT_READY"
    assert loaded.report_for(xrp_bucket).state == "REJECTED"
    assert "ARTIFACT_CHECKSUM_MISMATCH" in loaded.report_for(xrp_bucket).reason
    assert loaded.registry.state_for(eth_bucket).readiness.ready is False

    # Exact inference parity with Stage 2 offline loader
    btc_vec = _make_v2_feature_vector(asset=Asset.BTC)
    runtime_fc = loaded.registry.forecast(btc_vec, generated_at=NOW)
    offline_art = load_5m_model_artifact(btc_path)
    offline_pred = offline_art.predict_from_feature_map(
        {item.name: float(item.value) for item in btc_vec.features}
    )
    assert offline_pred.calibrated_p_up is not None
    assert float(runtime_fc.p_up) == pytest.approx(offline_pred.calibrated_p_up, abs=1e-7)
    assert runtime_fc.p_up + runtime_fc.p_down == Decimal("1")

    # L2_LOGISTIC works cleanly without phi feature
    sol_vec = _make_v2_feature_vector(asset=Asset.SOL, include_phi=False)
    sol_fc = loaded.registry.forecast(sol_vec, generated_at=NOW)
    assert Decimal("0") < sol_fc.p_up < Decimal("1")

    # No cross-bucket fallback on ETH-5m
    with pytest.raises(ModelNotReadyError, match="ETH-5m"):
        loaded.registry.forecast(
            _make_v2_feature_vector(asset=Asset.ETH), generated_at=NOW
        )

    # Residual model fails closed when binary_fair_prob_normal is missing
    with pytest.raises(ValueError, match="MISSING_REQUIRED_FEATURE:binary_fair_prob_normal"):
        loaded.registry.forecast(
            _make_v2_feature_vector(asset=Asset.BTC, include_phi=False), generated_at=NOW
        )

    # Past-only causality check rejects forecast <= trained_through
    with pytest.raises(ValueError, match="FORECAST_BEFORE_TRAINING_CUTOFF"):
        loaded.registry.forecast(
            _make_v2_feature_vector(asset=Asset.BTC, generated_at=TRAINED_THROUGH),
            generated_at=TRAINED_THROUGH,
        )

    # Schema mismatch fails closed
    with pytest.raises(ValueError, match="FEATURE_SCHEMA_MISMATCH"):
        loaded.registry.forecast(
            _make_v2_feature_vector(asset=Asset.BTC, schema_version="legacy-v1"),
            generated_at=NOW,
        )


def test_promotion_store_fail_closed_lifecycle_and_checksum_quarantine(
    tmp_path: Path,
) -> None:
    art_dir = tmp_path / "artifacts"
    art_dir.mkdir()
    store_path = art_dir / "promotions.json"

    btc_path = art_dir / "btc_5m_v2_artifact.json"
    btc_payload = _make_v2_artifact_payload(asset=Asset.BTC, go_verdict="GO")
    btc_path.write_text(json.dumps(btc_payload), encoding="utf-8")
    btc_art = load_verified_5m_artifact(btc_path)

    reg_result = load_paper_registry_from_corpus(None, artifact_dir=art_dir)
    btc_bucket = MarketBucket(Asset.BTC, Horizon.FIVE_MINUTES)
    eth_bucket = MarketBucket(Asset.ETH, Horizon.FIVE_MINUTES)
    forecast = reg_result.registry.forecast(_make_v2_feature_vector(), generated_at=NOW)

    # 1. Missing promotion store -> SHADOW_CANDIDATE / NONE / MODEL_NOT_PROMOTED
    empty_promos = load_promoted_models(store_path, registry=reg_result.registry)
    assert empty_promos == {}
    unpromoted = directional_paper_governance_decision(btc_bucket, forecast, empty_promos)
    assert unpromoted.paper_execution_allowed is False
    assert unpromoted.state is ModelGovernanceState.SHADOW_CANDIDATE
    assert unpromoted.execution_permission is ModelExecutionPermission.NONE
    assert unpromoted.reason == "MODEL_NOT_PROMOTED"

    # 2. NO_GO artifact cannot be promoted to LIMITED_PAPER
    with pytest.raises(ValueError, match="PAPER_PROMOTION_REQUIRES_GO_VERDICT"):
        ModelPromotionRecord(
            promotion_id="promo-bad",
            asset=Asset.BTC,
            horizon=Horizon.FIVE_MINUTES,
            model_id=btc_art.model_id,
            artifact_checksum=btc_art.artifact_checksum,
            artifact_path=str(btc_path),
            state=ModelGovernanceState.LIMITED_PAPER,
            execution_permission=ModelExecutionPermission.LIMITED_PAPER,
            promoted_at=NOW,
            promoted_by="quant-op",
            go_verdict="NO_GO",
            reason="should fail",
        )

    # 3. PAPER_RESEARCH_BASELINE can never be promoted
    with pytest.raises(ValueError, match="PAPER_RESEARCH_BASELINE_CANNOT_BE_PROMOTED"):
        ModelPromotionRecord(
            promotion_id="promo-baseline",
            asset=Asset.BTC,
            horizon=Horizon.FIVE_MINUTES,
            model_id=PAPER_RESEARCH_BASELINE_MODEL_VERSION,
            artifact_checksum=btc_art.artifact_checksum,
            artifact_path=str(btc_path),
            state=ModelGovernanceState.SHADOW_CANDIDATE,
            execution_permission=ModelExecutionPermission.NONE,
            promoted_at=NOW,
            promoted_by="quant-op",
            go_verdict="GO",
            reason="should fail",
        )

    # 4. Valid GO promotion authorizes exact bucket + model + checksum only
    record = ModelPromotionRecord(
        promotion_id="promo-btc-1",
        asset=Asset.BTC,
        horizon=Horizon.FIVE_MINUTES,
        model_id=btc_art.model_id,
        artifact_checksum=btc_art.artifact_checksum,
        artifact_path=str(btc_path),
        state=ModelGovernanceState.LIMITED_PAPER,
        execution_permission=ModelExecutionPermission.LIMITED_PAPER,
        promoted_at=NOW,
        promoted_by="quant-op",
        go_verdict="GO",
        reason="GO_VERIFIED",
    )
    save_promotion_record(store_path, record)
    active = load_promoted_models(store_path, registry=reg_result.registry)
    allowed = directional_paper_governance_decision(btc_bucket, forecast, active)
    assert allowed.paper_execution_allowed is True
    assert allowed.execution_permission is ModelExecutionPermission.LIMITED_PAPER
    assert allowed.promotion_id == "promo-btc-1"
    assert allowed.as_dict()["real_order_submission"] is False

    denied_eth = directional_paper_governance_decision(eth_bucket, forecast, active)
    assert denied_eth.paper_execution_allowed is False

    # 5. Retraining artifact on disk without re-promoting invalidates promotion via checksum check
    retrained_payload = _make_v2_artifact_payload(
        asset=Asset.BTC, go_verdict="GO", intercept=0.25
    )
    btc_path.write_text(json.dumps(retrained_payload), encoding="utf-8")
    reloaded = load_paper_registry_from_corpus(None, artifact_dir=art_dir)
    quarantined_map = load_promoted_models(store_path, registry=reloaded.registry)
    retrained_fc = reloaded.registry.forecast(_make_v2_feature_vector(), generated_at=NOW)
    quarantined = directional_paper_governance_decision(
        btc_bucket, retrained_fc, quarantined_map
    )
    assert quarantined.paper_execution_allowed is False
    assert quarantined.state is ModelGovernanceState.QUARANTINED
    assert quarantined.reason == "PROMOTION_CHECKSUM_MISMATCH"

    # 6. Revoking promotion retires permission
    btc_path.write_text(json.dumps(btc_payload), encoding="utf-8")
    revoke_bucket_promotion(store_path, btc_bucket, operator="quant-op", reason="STOP_TEST")
    revoked_reg = load_paper_registry_from_corpus(None, artifact_dir=art_dir)
    revoked_map = load_promoted_models(store_path, registry=revoked_reg.registry)
    revoked = directional_paper_governance_decision(btc_bucket, forecast, revoked_map)
    assert revoked.paper_execution_allowed is False
    assert revoked.state is ModelGovernanceState.RETIRED


def test_shadow_daemon_wires_v2_artifact_and_promote_cli(tmp_path: Path) -> None:
    art_dir = tmp_path / "artifacts"
    art_dir.mkdir()
    btc_path = art_dir / "btc_5m_v2_artifact.json"
    btc_payload = _make_v2_artifact_payload(asset=Asset.BTC, go_verdict="GO")
    btc_path.write_text(json.dumps(btc_payload), encoding="utf-8")
    store_path = art_dir / "promotions.json"

    paper = SQLitePaperRepository(tmp_path / "paper.sqlite3")
    shadow = SQLiteShadowRepository(tmp_path / "shadow.sqlite3")
    paper.initialize()
    shadow.initialize()
    window = new_evidence_window(
        aws_user_id="user",
        aws_account="account",
        aws_arn="arn:aws:iam::123456789012:user/test",
        started_at=NOW,
        commit="abcdef1234567890",
    )

    class _NoopClient:
        async def fetch_bucket(self, bucket: MarketBucket, *, observed_at: datetime) -> object:
            raise AssertionError("not called in unit test")

    daemon = ShadowDaemon(
        data_client=_NoopClient(),  # type: ignore[arg-type]
        paper_repository=paper,
        shadow_repository=shadow,
        evidence_window=window,
        report_dir=tmp_path,
        model_artifact_dir=art_dir,
        promotion_store_path=store_path,
    )
    btc_bucket = MarketBucket(Asset.BTC, Horizon.FIVE_MINUTES)
    features = _make_v2_feature_vector(asset=Asset.BTC)
    state = ShadowMarketState(
        bucket=btc_bucket,
        observed_at=NOW,
        discovery=None,
        up_book=None,
        down_book=None,
        fee_schedule=None,
        proxy_reference=None,
        official_reference=None,
        directional_features=features,
    )
    status = ShadowBucketModelStatus(
        asset=Asset.BTC,
        horizon=Horizon.FIVE_MINUTES,
        state=ShadowModelState.SHADOW_CANDIDATE,
        readiness=daemon._registry.state_for(btc_bucket).readiness,
        reason="READY",
    )

    forecast, readiness, meta = daemon._directional_forecast_for_features(
        state, features, model_status=status
    )
    assert forecast is not None
    assert readiness is not None and readiness.ready is True
    assert forecast.model_version == btc_payload["model_id"]
    assert meta["model_reason"] == "FIVE_MIN_V2_ARTIFACT_READY"
    assert meta["model_artifact_checksum"] == btc_payload["artifact_checksum"]
    assert meta["model_family"] == "RESIDUAL_LOGISTIC_ON_PHI"

    # Unpromoted initially
    before = directional_paper_governance_decision(
        btc_bucket, forecast, daemon._promoted_models
    )
    assert before.paper_execution_allowed is False

    # Promote via scripts/promote_5m_model.py CLI and hot-reload daemon
    cli_path = Path(__file__).resolve().parents[2] / "scripts" / "promote_5m_model.py"
    spec = importlib.util.spec_from_file_location("promote_5m_model", cli_path)
    assert spec is not None and spec.loader is not None
    cli_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli_mod)

    promoted_out = cli_mod.run_cli(
        action="promote-limited-paper",
        store_path=store_path,
        artifact_path=btc_path,
        asset=None,
        operator="emrah",
        reason="stage3_verification",
    )
    assert promoted_out["status"] == "PROMOTION_RECORDED"
    assert promoted_out["real_order_submission"] is False

    daemon.reload_models()
    after = directional_paper_governance_decision(
        btc_bucket, forecast, daemon._promoted_models
    )
    assert after.paper_execution_allowed is True
    assert after.execution_permission is ModelExecutionPermission.LIMITED_PAPER
    assert after.reason == "PROMOTED_MODEL_AUTHORIZED"

    status_out = cli_mod.run_cli(
        action="status",
        store_path=store_path,
        artifact_path=None,
        asset=None,
        operator="emrah",
        reason="",
    )
    assert status_out["record_count"] == 1

    revoked_out = cli_mod.run_cli(
        action="revoke",
        store_path=store_path,
        artifact_path=None,
        asset="BTC",
        operator="emrah",
        reason="burn_in_complete",
    )
    assert revoked_out["status"] == "PROMOTION_REVOKED"
    daemon.reload_models()
    final_gov = directional_paper_governance_decision(
        btc_bucket, forecast, daemon._promoted_models
    )
    assert final_gov.paper_execution_allowed is False
