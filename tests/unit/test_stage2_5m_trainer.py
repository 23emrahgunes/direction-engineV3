"""Stage 2 unit & regression tests for 4-asset 5m trainer, benchmarks, and prospective fix."""

from __future__ import annotations

import importlib.util
import json
import math
import random
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from direction_engine_v3.domain import Asset, Horizon
from direction_engine_v3.evaluation import (
    FIVE_MIN_ARTIFACT_SCHEMA_VERSION,
    FiveMinExample,
    TwoSidedValuation,
    evaluate_two_sided,
    load_5m_dataset,
    load_5m_model_artifact,
    render_5m_benchmark_markdown,
    run_5m_training_pipeline,
    run_sol5m_prospective_evaluation,
)
from direction_engine_v3.evaluation.five_minute_trainer import CORE_V2_FEATURES
from direction_engine_v3.features import DIRECTIONAL_FEATURE_SCHEMA_V2
from direction_engine_v3.storage.directional_corpus import (
    SOL5M_PROSPECTIVE_EVIDENCE_SCHEMA_VERSION,
    SOL5M_PROSPECTIVE_MINIMUM_LABELED_CONDITIONS,
    SQLiteDirectionalCorpusRepository,
)


def _norm_cdf(z: float) -> float:
    return 0.5 * (1.0 + math.erf(z / math.sqrt(2.0)))


def _seed_5m_v2_asset(
    store: SQLiteDirectionalCorpusRepository,
    *,
    asset: Asset,
    count: int = 160,
    targets: tuple[int, ...] = (60,),
    include_pricing: bool = True,
    lagging_clob: bool = True,
    seed: int = 42,
) -> None:
    """Populate realistic, deterministic 5m v2 checkpoint observations for one asset."""

    rng = random.Random(seed)
    base_ts = datetime(2026, 6, 1, 0, 0, tzinfo=UTC)
    for idx in range(count):
        cond_id = f"{asset.value.lower()}-5m-cond-{idx:04d}"
        cond_start = base_ts + timedelta(minutes=5 * idx)
        # Smooth analytical z-score + genuinely predictive microstructure imbalance
        latent_z = rng.gauss(0.0, 1.0)
        micro_edge = rng.gauss(0.0, 1.0)
        true_logit = 1.9 * latent_z + 1.9 * micro_edge
        true_p_up = 1.0 / (1.0 + math.exp(-true_logit))
        # Quasi-Monte Carlo threshold: exact U(0,1) marginal, low finite-sample variance
        qmc_u = ((idx + 0.5) * 0.6180339887498949 + seed * 0.137) % 1.0
        outcome_up = qmc_u < true_p_up

        for target in targets:
            obs_at = cond_start + timedelta(seconds=300 - target)
            phi_prob = min(0.995, max(0.005, _norm_cdf(latent_z)))
            tte_frac = target / 300.0
            twap_lock = max(0.0, min(1.0, (60.0 - target) / 60.0))
            log_m = latent_z * 0.0012
            noise = rng.gauss(0.0, 0.05)
            feat_map: dict[str, float] = {
                "ptb_normalized_distance": log_m,
                "log_moneyness": log_m,
                "tte_fraction": tte_frac,
                "twap_lock_fraction": twap_lock,
                "short_return": 0.0005 * micro_edge + 0.0001 * latent_z,
                "medium_return": 0.0006 * latent_z,
                "momentum": 0.0004 * micro_edge,
                "realized_volatility": 0.0015 + abs(noise) * 0.001,
                "volatility_acceleration": noise,
                "trade_imbalance": 0.55 * micro_edge,
                "external_book_imbalance": 0.50 * micro_edge,
                "microprice_distance": 0.0003 * micro_edge,
                "flip_rate": 0.15 + abs(noise) * 0.1,
                "regime_score": 0.50 + noise,
                "official_ptb_distance": log_m * 0.95,
                "spot_vs_twap_basis": 0.00015 * micro_edge,
                "vol_scaled_distance": latent_z,
                "binary_fair_prob_normal": phi_prob,
                "return_10s": 0.0004 * micro_edge,
                "return_30s": 0.0006 * micro_edge,
                "return_60s": 0.0006 * latent_z,
                "realized_vol_per_sqrt_sec": 0.00012 + abs(noise) * 0.00005,
                "trade_imbalance_30s": 0.60 * micro_edge,
                "book_imbalance_l5": 0.55 * micro_edge,
                "btc_lead_return_30s": 0.0003 * micro_edge,
                "real_spot_perp_basis": 0.00005 * noise,
            }
            features_list = [
                {
                    "name": name,
                    "value": val,
                    "source_ts": (obs_at - timedelta(seconds=1)).isoformat(),
                }
                for name, val in feat_map.items()
            ]
            # CLOB mid reflects analytical distance (Phi(z)) but lags microstructure imbalance
            clob_mid = phi_prob if lagging_clob else true_p_up
            clob_mid = min(0.95, max(0.05, clob_mid))
            valuation: dict[str, object]
            if include_pricing:
                spread_half = 0.01
                fee_up = 0.25 * (clob_mid * (1.0 - clob_mid)) ** 2
                fee_down = 0.25 * ((1.0 - clob_mid) * clob_mid) ** 2
                valuation = {
                    "up_best_bid": max(0.01, clob_mid - spread_half),
                    "up_best_ask": min(0.99, clob_mid + spread_half),
                    "down_best_bid": max(0.01, (1.0 - clob_mid) - spread_half),
                    "down_best_ask": min(0.99, (1.0 - clob_mid) + spread_half),
                    "up_all_in_cost": min(0.99, clob_mid + spread_half + fee_up),
                    "down_all_in_cost": min(0.99, (1.0 - clob_mid) + spread_half + fee_down),
                    "up_fill_fraction": 1.0,
                    "down_fill_fraction": 1.0,
                    "implied_p_up_mid": clob_mid,
                    "up_spread": 2.0 * spread_half,
                    "down_spread": 2.0 * spread_half,
                    "fee_formula_mode": "dynamic_crypto_curve",
                }
            else:
                valuation = {"up_all_in_cost": None, "down_all_in_cost": None}

            store.save_checkpoint_observation(
                checkpoint_id=f"{cond_id}-{target}s",
                asset=asset,
                horizon=Horizon.FIVE_MINUTES,
                condition_id=cond_id,
                checkpoint_target_tte_seconds=target,
                feature_schema_version=DIRECTIONAL_FEATURE_SCHEMA_V2,
                observed_at=obs_at,
                actual_tte_seconds=target,
                payload={
                    "feature_vector": {
                        "feature_set_version": DIRECTIONAL_FEATURE_SCHEMA_V2,
                        "generated_at": obs_at.isoformat(),
                        "features": features_list,
                    },
                    "valuation_pricing": valuation,
                },
            )
        resolved_at = cond_start + timedelta(minutes=5, seconds=5)
        store.attach_verified_outcome_to_condition_once(
            condition_id=cond_id,
            outcome={
                "settlement_source_kind": "OFFICIAL",
                "outcome_up": outcome_up,
                "official_resolved_at": resolved_at.isoformat(),
            },
            official_resolved_at=resolved_at,
            attached_at=resolved_at + timedelta(seconds=2),
        )


def test_evaluate_two_sided_picks_positive_ev_underdog_and_abstains_low_edge() -> None:
    now = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
    # Row 1: p_up=0.60, UP costs 0.72 (negative edge), DOWN costs 0.25 (underdog +0.14 edge!)
    ex_underdog = FiveMinExample(
        checkpoint_id="cp-underdog",
        condition_id="cond-underdog",
        asset=Asset.BTC,
        target=60,
        observed_at=now,
        feature_map={},
        outcome_up=False,  # DOWN wins!
        valuation=TwoSidedValuation(
            up_all_in_cost=0.72,
            down_all_in_cost=0.25,
            implied_p_up_mid=0.73,
            up_fill_fraction=1.0,
            down_fill_fraction=1.0,
        ),
    )
    # Row 2: p_up=0.52, UP costs 0.51, DOWN costs 0.49 -> both edges < 0.03 after 0.01 buffer
    ex_abstain = FiveMinExample(
        checkpoint_id="cp-abstain",
        condition_id="cond-abstain",
        asset=Asset.BTC,
        target=60,
        observed_at=now + timedelta(minutes=5),
        feature_map={},
        outcome_up=True,
        valuation=TwoSidedValuation(
            up_all_in_cost=0.51,
            down_all_in_cost=0.49,
            implied_p_up_mid=0.51,
            up_fill_fraction=1.0,
            down_fill_fraction=1.0,
        ),
    )

    metrics = evaluate_two_sided(
        "TEST_MODEL",
        (ex_underdog, ex_abstain),
        (0.60, 0.52),
        min_net_edge=0.03,
        uncertainty_buffer=0.01,
    )
    assert metrics.conditions == 2
    assert metrics.pricing_coverage == pytest.approx(1.0)
    assert metrics.trade_count == 1
    assert metrics.trade_rate == pytest.approx(0.5)
    assert metrics.win_rate == pytest.approx(1.0)
    # Expected edge on DOWN = (1 - 0.60) - 0.25 - 0.01 = 0.14
    assert metrics.mean_expected_net_edge == pytest.approx(0.14)
    # Realized PnL on DOWN win at cost 0.25 = +0.75
    assert metrics.realized_after_cost_ev == pytest.approx(0.75)
    assert metrics.replay_pnl == pytest.approx(0.75)
    assert metrics.maximum_drawdown == pytest.approx(0.0)


def test_four_asset_5m_training_isolation_benchmarks_and_artifact_roundtrip(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "directional_corpus.sqlite3"
    store = SQLiteDirectionalCorpusRepository(db_path)
    store.initialize()

    for idx, asset in enumerate(Asset):
        _seed_5m_v2_asset(
            store,
            asset=asset,
            count=180,
            targets=(60,),
            include_pricing=True,
            lagging_clob=True,
            seed=2026 + idx * 17,
        )

    checksums: dict[Asset, str] = {}
    go_assets: list[Asset] = []
    for asset in Asset:
        result = run_5m_training_pipeline(
            db_path,
            asset=asset,
            code_sha="deadbeef1234",
            minimum_final_conditions=30,
        )
        assert result.asset is asset
        assert result.dataset.unique_conditions == 180
        assert result.dataset.leakage_violations == 0
        assert result.dataset.label_conflicts == 0
        # 3-way benchmark table contains all five models
        assert set(result.benchmarks.keys()) == {
            "BASE_RATE",
            "CLOB_IMPLIED_PROB",
            "BINARY_OPTION_NORMAL",
            "L2_LOGISTIC",
            "RESIDUAL_LOGISTIC_ON_PHI",
        }
        winner = result.winner_metrics
        assert winner is not None
        assert winner.brier_skill_vs_clob is not None
        assert winner.brier_skill_vs_clob > 0.0
        assert winner.logloss_delta_vs_clob is not None
        assert winner.logloss_delta_vs_clob < 0.0
        assert winner.brier < result.benchmarks["BASE_RATE"].brier
        assert winner.log_loss < result.benchmarks["BASE_RATE"].log_loss
        assert winner.trade_count > 0
        assert winner.realized_after_cost_ev is not None
        assert winner.realized_after_cost_ev > 0.0
        if result.verdict == "GO":
            assert result.marker == f"FIVE_MIN_{asset.value}_GO"
            assert result.failed_gates == ()
            go_assets.append(asset)
        else:
            # Any non-GO on finite 36-row holdout must only be strict calibration gate
            assert set(result.failed_gates) <= {"CALIBRATION_ECE_TOO_HIGH"}

        # Markdown benchmark report contains table and safety metadata
        md = render_5m_benchmark_markdown(result)
        assert f"# {asset.value}-5m Offline Training & 3-Way Benchmark" in md
        assert "CLOB_IMPLIED_PROB" in md
        assert "BINARY_OPTION_NORMAL" in md
        assert "RESIDUAL_LOGISTIC_ON_PHI" in md
        assert "`real_order_submission`: `false`" in md

        # Persist artifact, verify reproducibility and SHA-256 tamper rejection
        assert result.artifact_payload is not None
        assert (
            result.artifact_payload["artifact_schema_version"] == FIVE_MIN_ARTIFACT_SCHEMA_VERSION
        )
        assert result.artifact_payload["asset"] == asset.value
        assert result.artifact_payload["horizon"] == "5m"
        assert result.artifact_payload["execution_permission"] == "NONE"
        assert result.artifact_payload["real_order_submission"] is False

        if asset is Asset.BTC:
            result_repeat = run_5m_training_pipeline(
                db_path,
                asset=asset,
                code_sha="deadbeef1234",
                minimum_final_conditions=30,
            )
            assert result_repeat.artifact_payload is not None
            assert (
                result_repeat.artifact_payload["artifact_checksum"]
                == result.artifact_payload["artifact_checksum"]
            )
        checksums[asset] = str(result.artifact_payload["artifact_checksum"])

        art_path = tmp_path / f"{asset.value.lower()}_5m_v2_artifact.json"
        art_path.write_text(json.dumps(result.artifact_payload, indent=2), encoding="utf-8")
        loaded = load_5m_model_artifact(art_path)
        assert loaded.ready is True
        assert loaded.asset is asset
        assert loaded.horizon is Horizon.FIVE_MINUTES
        assert loaded.artifact_checksum == checksums[asset]

        # Inference works on a real example from this asset
        assert result.selected_checkpoint is not None
        sample_ex = result.dataset.conditions[-1].examples_by_target[result.selected_checkpoint]
        pred = loaded.predict_from_feature_map(sample_ex.feature_map)
        assert pred.status == "READY"
        assert pred.calibrated_p_up is not None
        assert 0.0 < pred.calibrated_p_up < 1.0

        # Tampering with a single weight fails SHA-256 integrity check
        tampered = json.loads(art_path.read_text(encoding="utf-8"))
        tampered["model"]["intercept"] = float(tampered["model"]["intercept"]) + 0.12345
        tampered_path = tmp_path / f"{asset.value.lower()}_tampered.json"
        tampered_path.write_text(json.dumps(tampered), encoding="utf-8")
        bad = load_5m_model_artifact(tampered_path)
        assert bad.ready is False
        assert "ARTIFACT_CHECKSUM_MISMATCH" in bad.reason

    # All 4 assets have distinct dataset fingerprints & artifact checksums (strict isolation)
    assert len(set(checksums.values())) == 4
    assert len(go_assets) >= 2


def test_leakage_future_source_ts_and_forbidden_clob_feature_block_training(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "leak.sqlite3"
    store = SQLiteDirectionalCorpusRepository(db_path)
    store.initialize()
    _seed_5m_v2_asset(store, asset=Asset.SOL, count=40, targets=(60,), seed=101)

    # Inject one row with a future source_ts (> observed_at)
    obs_at = datetime(2026, 6, 2, 0, 0, tzinfo=UTC)
    bad_features = [
        {
            "name": name,
            "value": 0.1,
            "source_ts": (obs_at + timedelta(seconds=10)).isoformat(),
        }
        for name in CORE_V2_FEATURES
    ]
    store.save_checkpoint_observation(
        checkpoint_id="sol-leak-future",
        asset=Asset.SOL,
        horizon=Horizon.FIVE_MINUTES,
        condition_id="sol-cond-leak-future",
        checkpoint_target_tte_seconds=60,
        feature_schema_version=DIRECTIONAL_FEATURE_SCHEMA_V2,
        observed_at=obs_at,
        actual_tte_seconds=60,
        payload={
            "feature_vector": {
                "feature_set_version": DIRECTIONAL_FEATURE_SCHEMA_V2,
                "generated_at": obs_at.isoformat(),
                "features": bad_features,
            }
        },
    )
    resolved_at = obs_at + timedelta(seconds=70)
    store.attach_verified_outcome_to_condition_once(
        condition_id="sol-cond-leak-future",
        outcome={
            "settlement_source_kind": "OFFICIAL",
            "outcome_up": True,
            "official_resolved_at": resolved_at.isoformat(),
        },
        official_resolved_at=resolved_at,
        attached_at=resolved_at + timedelta(seconds=1),
    )

    # Also inject a row containing a forbidden CLOB feature name
    obs_at_2 = obs_at + timedelta(minutes=5)
    clob_features = [
        {"name": name, "value": 0.1, "source_ts": (obs_at_2 - timedelta(seconds=1)).isoformat()}
        for name in CORE_V2_FEATURES
    ] + [
        {
            "name": "polymarket_clob_up_mid",
            "value": 0.55,
            "source_ts": (obs_at_2 - timedelta(seconds=1)).isoformat(),
        }
    ]
    store.save_checkpoint_observation(
        checkpoint_id="sol-leak-clob",
        asset=Asset.SOL,
        horizon=Horizon.FIVE_MINUTES,
        condition_id="sol-cond-leak-clob",
        checkpoint_target_tte_seconds=60,
        feature_schema_version=DIRECTIONAL_FEATURE_SCHEMA_V2,
        observed_at=obs_at_2,
        actual_tte_seconds=60,
        payload={
            "feature_vector": {
                "feature_set_version": DIRECTIONAL_FEATURE_SCHEMA_V2,
                "generated_at": obs_at_2.isoformat(),
                "features": clob_features,
            }
        },
    )
    resolved_at_2 = obs_at_2 + timedelta(seconds=70)
    store.attach_verified_outcome_to_condition_once(
        condition_id="sol-cond-leak-clob",
        outcome={
            "settlement_source_kind": "OFFICIAL",
            "outcome_up": False,
            "official_resolved_at": resolved_at_2.isoformat(),
        },
        official_resolved_at=resolved_at_2,
        attached_at=resolved_at_2 + timedelta(seconds=1),
    )

    dataset = load_5m_dataset(db_path, asset=Asset.SOL, code_sha="abc")
    assert dataset.leakage_violations == 2
    result = run_5m_training_pipeline(
        db_path, asset=Asset.SOL, code_sha="abc", minimum_final_conditions=5
    )
    assert result.verdict == "NO_GO"
    assert "DATA_INTEGRITY_BLOCKED" in result.failed_gates
    assert result.artifact_payload is None


def test_insufficient_pricing_coverage_returns_insufficient_evidence(tmp_path: Path) -> None:
    db_path = tmp_path / "noprice.sqlite3"
    store = SQLiteDirectionalCorpusRepository(db_path)
    store.initialize()
    _seed_5m_v2_asset(
        store, asset=Asset.ETH, count=80, targets=(60,), include_pricing=False, seed=303
    )

    result = run_5m_training_pipeline(
        db_path, asset=Asset.ETH, code_sha="abc", minimum_final_conditions=15
    )
    assert result.verdict == "INSUFFICIENT_EVIDENCE"
    assert "INSUFFICIENT_ECONOMIC_PRICING_COVERAGE" in result.failed_gates


def test_sol5m_prospective_handles_none_probability_and_computes_two_sided_ev(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "prospective.sqlite3"
    store = SQLiteDirectionalCorpusRepository(db_path)
    store.initialize()

    total_rows = SOL5M_PROSPECTIVE_MINIMUM_LABELED_CONDITIONS + 4
    base_ts = datetime(2026, 6, 1, 0, 0, tzinfo=UTC)
    for idx in range(total_rows):
        cond_id = f"sol-prosp-{idx:04d}"
        obs_at = base_ts + timedelta(minutes=5 * idx)
        is_missing_prob = idx < 2
        if is_missing_prob:
            cal_p = None
            pred_side = None
            sel_p = None
            sel_cost = None
            up_cost = 0.52
            down_cost = 0.50
            pricing_status = "MISSING_PREDICTION"
        elif idx == 2:
            # Underdog opportunity: p_up=0.60, UP=0.72, DOWN=0.25 -> DOWN wins (+0.75)
            cal_p = 0.60
            pred_side = "UP"
            sel_p = 0.60
            sel_cost = 0.72
            up_cost = 0.72
            down_cost = 0.25
            pricing_status = "PRICED"
        else:
            cal_p = 0.72 if (idx % 2 == 0) else 0.28
            pred_side = "UP" if cal_p >= 0.5 else "DOWN"
            sel_p = cal_p if pred_side == "UP" else (1.0 - cal_p)
            up_cost = 0.55 if pred_side == "UP" else 0.45
            down_cost = 0.45 if pred_side == "UP" else 0.55
            sel_cost = up_cost if pred_side == "UP" else down_cost
            pricing_status = "PRICED"

        store.save_sol5m_prospective_evidence(
            evidence_id=f"ev-{cond_id}",
            condition_id=cond_id,
            market_id=f"mkt-{cond_id}",
            checkpoint_target_tte_seconds=45,
            evidence_schema_version=SOL5M_PROSPECTIVE_EVIDENCE_SCHEMA_VERSION,
            feature_schema_version=DIRECTIONAL_FEATURE_SCHEMA_V2,
            model_id="FIVE_MIN_SOL_60S_RESIDUAL_LOGISTIC_ON_PHI",
            model_artifact_checksum="abc123",
            observed_at=obs_at,
            actual_tte_seconds=45,
            predicted_side=pred_side,
            raw_model_probability=cal_p,
            calibrated_probability=cal_p,
            selected_probability=sel_p,
            selected_side_executable_cost=sel_cost,
            up_executable_cost=up_cost,
            down_executable_cost=down_cost,
            pricing_status=pricing_status,
            timing_status="ON_TIME",
            payload=(
                {
                    "idx": idx,
                    "pricing_diagnostics": {
                        "up": {"fill_fraction": "1"},
                        "down": {"fill_fraction": "1"},
                    },
                }
                if pricing_status == "PRICED"
                else {"idx": idx}
            ),
        )
        outcome_up = False if idx == 2 else (idx % 2 == 0)
        resolved_at = obs_at + timedelta(seconds=50)
        outcome_json = json.dumps(
            {
                "settlement_source_kind": "OFFICIAL",
                "outcome_up": outcome_up,
                "official_resolved_at": resolved_at.isoformat(),
            }
        )
        with sqlite3.connect(db_path) as conn:
            conn.execute(
                "UPDATE sol5m_prospective_evidence SET outcome_json=? WHERE condition_id=?",
                (outcome_json, cond_id),
            )

    res = run_sol5m_prospective_evaluation(db_path)
    assert res.marker == "SOL5M_PROSPECTIVE_EVIDENCE_READY_FOR_GO_NO_GO"
    assert res.labeled_unique_conditions == total_rows
    assert res.predicted_labeled_conditions == total_rows - 2
    assert res.brier is not None
    assert res.log_loss is not None
    assert res.edge_filtered_trade_count == total_rows - 2
    assert res.edge_filtered_after_cost_ev is not None
    assert res.edge_filtered_after_cost_ev > 0.0
    assert res.edge_filtered_replay_pnl is not None
    assert res.edge_filtered_replay_pnl > 0.0


def test_train_5m_models_cli_writes_reports_and_verified_artifacts(tmp_path: Path) -> None:
    script_path = Path(__file__).resolve().parents[2] / "scripts" / "train_5m_models.py"
    spec = importlib.util.spec_from_file_location("train_5m_models", script_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    db_path = tmp_path / "cli.sqlite3"
    store = SQLiteDirectionalCorpusRepository(db_path)
    store.initialize()
    _seed_5m_v2_asset(store, asset=Asset.XRP, count=80, targets=(60,), seed=777)

    artifact_dir = tmp_path / "artifacts"
    report_dir = tmp_path / "reports"
    summary = module.run_cli(
        db_path=db_path,
        asset_arg="XRP",
        schema_version=DIRECTIONAL_FEATURE_SCHEMA_V2,
        min_net_edge=0.03,
        uncertainty_buffer=0.01,
        minimum_final_conditions=15,
        artifact_dir=artifact_dir,
        report_dir=report_dir,
        code_sha="cli-smoke-sha",
    )
    assert summary["status"] == "FIVE_MINUTE_TRAINING_COMPLETED"
    assert summary["real_order_submission"] is False
    assert summary["execution_permission"] == "NONE"
    xrp_info = summary["assets"]["XRP"]
    assert Path(xrp_info["report_path"]).exists()
    assert xrp_info["artifact_path"] is not None
    loaded = load_5m_model_artifact(Path(xrp_info["artifact_path"]))
    assert loaded.ready is True
    assert loaded.asset is Asset.XRP
