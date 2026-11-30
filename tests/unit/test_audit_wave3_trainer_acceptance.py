"""Audit remediation tests for Wave 3: F10 (Bootstrap), F11 (Matched CLOB), F12 (Holdout Min)."""

from __future__ import annotations

import math
import random
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from direction_engine_v3.domain import Asset, Horizon
from direction_engine_v3.evaluation.five_minute_trainer import (
    CORE_V2_FEATURES,
    BootstrapUncertainty,
    FiveMinExample,
    TwoSidedValuation,
    _bootstrap_trade_uncertainty,
    _evaluate_go_gates,
    evaluate_two_sided,
    run_5m_training_pipeline,
)
from direction_engine_v3.features import DIRECTIONAL_FEATURE_SCHEMA_V2
from direction_engine_v3.storage.directional_corpus import SQLiteDirectionalCorpusRepository

BASE_TS = datetime(2026, 7, 1, 0, 0, tzinfo=UTC)


def _example(
    idx: int,
    *,
    outcome_up: bool,
    up_cost: float | None = 0.45,
    down_cost: float | None = 0.58,
    implied_p_up_mid: float | None = 0.50,
    target: int = 60,
) -> FiveMinExample:
    return FiveMinExample(
        checkpoint_id=f"cp-{idx:03d}",
        condition_id=f"cond-{idx:03d}",
        asset=Asset.BTC,
        target=target,
        observed_at=BASE_TS + timedelta(minutes=5 * idx),
        feature_map={},
        outcome_up=outcome_up,
        valuation=TwoSidedValuation(
            up_all_in_cost=up_cost,
            down_all_in_cost=down_cost,
            implied_p_up_mid=implied_p_up_mid,
            up_fill_fraction=1.0 if up_cost is not None else None,
            down_fill_fraction=1.0 if down_cost is not None else None,
        ),
    )


# ---------------------------------------------------------------------------
# F10: Seedable circular block bootstrap does not collapse on powers of 2
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("n", [8, 16, 32])
def test_f10_bootstrap_non_zero_ci_width_on_power_of_two_sample_sizes(n: int) -> None:
    examples = tuple(
        _example(i, outcome_up=(i % 2 == 0), up_cost=0.45, down_cost=0.58) for i in range(n)
    )
    probs = tuple(0.75 for _ in range(n))  # Triggers UP buy on every row

    u1 = _bootstrap_trade_uncertainty(
        examples, probs, min_net_edge=0.03, uncertainty_buffer=0.01, seed=12345
    )
    u2 = _bootstrap_trade_uncertainty(
        examples, probs, min_net_edge=0.03, uncertainty_buffer=0.01, seed=12345
    )
    u_diff = _bootstrap_trade_uncertainty(
        examples, probs, min_net_edge=0.03, uncertainty_buffer=0.01, seed=99999
    )

    assert u1.status == "OK"
    assert u1.method == "circular_block_bootstrap"
    assert u1.block_length >= 2
    assert u1.trade_count == n
    assert u1.realized_ev_p05 is not None
    assert u1.realized_ev_p50 is not None
    assert u1.realized_ev_p95 is not None
    assert u1.realized_ev_p95 > u1.realized_ev_p05  # Must NEVER collapse to zero width!
    assert u1.replay_pnl_p95 is not None and u1.replay_pnl_p05 is not None
    assert u1.replay_pnl_p95 > u1.replay_pnl_p05
    assert u1.positive_ev_fraction is not None
    assert 0.0 <= u1.positive_ev_fraction <= 1.0
    # Deterministic reproducibility for fixed seed
    assert u1 == u2
    assert u_diff.seed == 99999


def test_f10_bootstrap_uncertainty_gates_go_decision() -> None:
    examples = tuple(
        _example(i, outcome_up=(i % 3 != 0), up_cost=0.45, down_cost=0.60, implied_p_up_mid=0.50)
        for i in range(12)
    )
    winner = evaluate_two_sided("L2_LOGISTIC", examples, tuple(0.72 for _ in range(12)))
    base = evaluate_two_sided("BASE_RATE", examples, tuple(0.50 for _ in range(12)))

    uncertain = BootstrapUncertainty(
        status="OK",
        resamples=500,
        trade_count=12,
        realized_ev_p05=-0.18,
        realized_ev_p50=0.01,
        realized_ev_p95=0.19,
        replay_pnl_p05=-2.16,
        replay_pnl_p50=0.12,
        replay_pnl_p95=2.28,
        method="circular_block_bootstrap",
        block_length=2,
        positive_ev_fraction=0.52,  # Below 0.65 threshold
        seed=42,
    )
    failed, _ = _evaluate_go_gates(
        winner=winner,
        base=base,
        clob=None,
        clob_coverage=1.0,
        folds=(),
        uncertainty=uncertain,
    )
    assert "BOOTSTRAP_EV_UNCERTAINTY_TOO_HIGH" in failed

    insufficient = BootstrapUncertainty(
        status="INSUFFICIENT_TRADES",
        resamples=0,
        trade_count=3,
        realized_ev_p05=None,
        realized_ev_p50=None,
        realized_ev_p95=None,
        replay_pnl_p05=None,
        replay_pnl_p50=None,
        replay_pnl_p95=None,
    )
    failed_ins, _ = _evaluate_go_gates(
        winner=winner,
        base=base,
        clob=None,
        clob_coverage=1.0,
        folds=(),
        uncertainty=insufficient,
    )
    assert "BOOTSTRAP_UNCERTAINTY_INSUFFICIENT_TRADES" in failed_ins


# ---------------------------------------------------------------------------
# F11: Matched-subset model vs CLOB comparison prevents unmatched-subset illusion
# ---------------------------------------------------------------------------


def test_f11_matched_clob_comparison_rejects_unmatched_subset_illusion() -> None:
    # First 10 rows have CLOB mid: CLOB is sharper (0.85 / 0.15) than model (0.55 / 0.45).
    matched_rows = tuple(
        _example(
            i,
            outcome_up=(i % 2 == 0),
            up_cost=0.50,
            down_cost=0.52,
            implied_p_up_mid=0.85 if (i % 2 == 0) else 0.15,
        )
        for i in range(10)
    )
    # Next 10 rows have NO CLOB mid: model is near-perfect (0.98 / 0.02), pulling overall Brier down
    unmatched_rows = tuple(
        _example(
            10 + i,
            outcome_up=(i % 2 == 0),
            up_cost=None,
            down_cost=None,
            implied_p_up_mid=None,
        )
        for i in range(10)
    )
    all_examples = matched_rows + unmatched_rows
    model_probs = tuple(0.55 if (i % 2 == 0) else 0.45 for i in range(10)) + tuple(
        0.98 if (i % 2 == 0) else 0.02 for i in range(10)
    )
    clob_only = evaluate_two_sided(
        "CLOB_IMPLIED_PROB",
        matched_rows,
        tuple(0.85 if (i % 2 == 0) else 0.15 for i in range(10)),
    )
    model_metrics = evaluate_two_sided("L2_LOGISTIC", all_examples, model_probs)
    base_metrics = evaluate_two_sided("BASE_RATE", all_examples, tuple(0.50 for _ in range(20)))

    # Overall model Brier (~0.101) looks "better" than CLOB Brier (0.0225? wait: let's check both)
    assert model_metrics.matched_clob_count == 10
    assert model_metrics.excluded_from_clob_count == 10
    assert model_metrics.clob_coverage == pytest.approx(0.50)
    assert model_metrics.matched_model_brier is not None
    assert model_metrics.matched_clob_brier is not None
    # On the EXACT matched rows, model (0.2025) is strictly WORSE than CLOB (0.0225)!
    assert model_metrics.matched_model_brier == pytest.approx(0.2025)
    assert model_metrics.matched_clob_brier == pytest.approx(0.0225)
    assert model_metrics.matched_model_brier > model_metrics.matched_clob_brier
    assert model_metrics.brier_skill_vs_clob is not None and model_metrics.brier_skill_vs_clob < 0.0
    assert (
        model_metrics.logloss_delta_vs_clob is not None
        and model_metrics.logloss_delta_vs_clob > 0.0
    )
    # Even if someone constructed overall Brier < CLOB Brier via unmatched easy rows,
    # the GO gate compares strictly on matched_model vs matched_clob and FAILS!
    failed, _ = _evaluate_go_gates(
        winner=model_metrics,
        base=base_metrics,
        clob=clob_only,
        clob_coverage=0.50,
        folds=(),
        uncertainty=BootstrapUncertainty(
            "OK", 500, 10, 0.01, 0.05, 0.09, 0.1, 0.5, 0.9, positive_ev_fraction=0.95
        ),
    )
    assert "DOES_NOT_BEAT_CLOB_IMPLIED_PROB" in failed

    # Also verify missing CLOB benchmark fails closed with INSUFFICIENT_CLOB_BENCHMARK_COVERAGE
    no_clob_metrics = evaluate_two_sided(
        "L2_LOGISTIC",
        unmatched_rows,
        tuple(0.95 if (i % 2 == 0) else 0.05 for i in range(10)),
    )
    assert no_clob_metrics.matched_clob_count == 0
    assert no_clob_metrics.brier_skill_vs_clob is None
    failed_no_clob, _ = _evaluate_go_gates(
        winner=no_clob_metrics,
        base=evaluate_two_sided("BASE_RATE", unmatched_rows, tuple(0.5 for _ in range(10))),
        clob=None,
        clob_coverage=0.0,
        folds=(),
        uncertainty=None,
    )
    assert "INSUFFICIENT_CLOB_BENCHMARK_COVERAGE" in failed_no_clob


# ---------------------------------------------------------------------------
# F12: Post-filter holdout minimum enforced + zero final-holdout leakage
# ---------------------------------------------------------------------------


def _seed_condition(
    store: SQLiteDirectionalCorpusRepository,
    *,
    asset: Asset,
    idx: int,
    targets: tuple[int, ...],
    rng: random.Random,
    flip_outcome: bool = False,
) -> None:
    cond_id = f"{asset.value.lower()}-f12-{idx:04d}"
    cond_start = BASE_TS + timedelta(minutes=5 * idx)
    latent = rng.gauss(0.0, 1.0)
    true_p = 1.0 / (1.0 + math.exp(-2.2 * latent))
    outcome_up = ((idx % 2 == 0) if abs(latent) < 0.15 else (true_p >= 0.5))
    if flip_outcome:
        outcome_up = not outcome_up

    for target in targets:
        obs_at = cond_start + timedelta(seconds=300 - target)
        feat_map = {name: latent * 0.01 + rng.gauss(0.0, 0.002) for name in CORE_V2_FEATURES}
        feat_map["tte_fraction"] = target / 300.0
        feat_map["twap_lock_fraction"] = max(0.0, min(1.0, (60.0 - target) / 60.0))
        feat_map["realized_volatility"] = 0.002 + abs(rng.gauss(0.0, 0.0005))
        features_list = [
            {
                "name": name,
                "value": val,
                "source_ts": (obs_at - timedelta(seconds=1)).isoformat(),
            }
            for name, val in feat_map.items()
        ]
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
                "valuation_pricing": {
                    "up_all_in_cost": 0.48,
                    "down_all_in_cost": 0.54,
                    "implied_p_up_mid": 0.50,
                },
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
        attached_at=resolved_at + timedelta(seconds=1),
    )


def test_f12_post_filter_holdout_minimum_rejects_sparse_selected_checkpoint(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "f12_sparse.sqlite3"
    store = SQLiteDirectionalCorpusRepository(db_path)
    store.initialize()
    rng = random.Random(77)

    # 120 dev conditions have 60s checkpoint -> 60s is selected in dev CV.
    for idx in range(120):
        _seed_condition(store, asset=Asset.BTC, idx=idx, targets=(60,), rng=rng)
    # 30 final conditions exist globally (passes global >=30),
    # BUT only 2 of them have the selected 60s checkpoint (the other 28 only have 120s)!
    for idx in range(120, 150):
        targets = (60,) if idx < 122 else (120,)
        _seed_condition(store, asset=Asset.BTC, idx=idx, targets=targets, rng=rng)

    result = run_5m_training_pipeline(
        db_path,
        asset=Asset.BTC,
        code_sha="testsha",
        minimum_final_conditions=30,
    )
    assert result.verdict == "INSUFFICIENT_EVIDENCE"
    assert "FINAL_CHECKPOINT_HOLDOUT_INSUFFICIENT" in result.failed_gates
    assert result.artifact_payload is None


def test_f12_final_holdout_cannot_influence_model_selection_or_weights(
    tmp_path: Path,
) -> None:
    db_a = tmp_path / "a.sqlite3"
    db_b = tmp_path / "b.sqlite3"
    store_a = SQLiteDirectionalCorpusRepository(db_a)
    store_b = SQLiteDirectionalCorpusRepository(db_b)
    store_a.initialize()
    store_b.initialize()

    rng_a = random.Random(1001)
    rng_b = random.Random(1001)
    for idx in range(150):
        is_final = idx >= 120
        _seed_condition(store_a, asset=Asset.SOL, idx=idx, targets=(60, 120), rng=rng_a)
        _seed_condition(
            store_b,
            asset=Asset.SOL,
            idx=idx,
            targets=(60, 120),
            rng=rng_b,
            flip_outcome=is_final,  # Completely invert all final holdout labels in DB B!
        )

    res_a = run_5m_training_pipeline(
        db_a, asset=Asset.SOL, code_sha="sha", minimum_final_conditions=30
    )
    res_b = run_5m_training_pipeline(
        db_b, asset=Asset.SOL, code_sha="sha", minimum_final_conditions=30
    )
    assert res_a.artifact_payload is not None and res_b.artifact_payload is not None
    # Selection, checkpoint, family, regularization, and fitted weights MUST be identical!
    assert res_a.selected_checkpoint == res_b.selected_checkpoint
    assert res_a.selected_model_family == res_b.selected_model_family
    assert res_a.selected_regularization == res_b.selected_regularization
    assert res_a.artifact_payload["model"] == res_b.artifact_payload["model"]
