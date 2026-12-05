"""Audit Round 2 remediation tests covering all 11 residual counterexamples.

Verifies fixes for:
- F01: Delayed REST snapshot cannot roll back a synchronized local Binance book (101 -> 100).
- F15: Transient CLOB_CONDITION_NOT_FOUND retries with backoff instead of TERMINAL_VOID.
- F04: Missing/NaN/out-of-range matched_clob_count or clob_coverage blocks GO_PAPER_CANDIDATE.
- F03: Wrong checkpoint policy or post-report-timestamp trades excluded from burn-in evidence.
- F05: Submit-time book age (16s > 15s) and fee age (31s > 30s) reject paper execution.
- F08: Submit-time checkpoint drift (47s < 48s lower bound) rejects paper execution.
- F16: Readiness report & training_ready_records reject features timestamped 1h after observed_at.
- EXTRA-1: Missing or NaN fill_fraction rejected across all four offline evaluators.
- F17: PolyBolt post-2026-11-30 schema (provider filter + redacted chainlink_api_key in auth).
- F02: Polymarket post-2026-11-20 crypto fees (BTC 5m/15m=0.05, other crypto=0.01, fail-closed).
- F10-SOL: Legacy SOL bootstrap uses circular block bootstrap and does not collapse at n=16.
"""

from __future__ import annotations

import json
import math
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from direction_engine_v3.adapters.binance import parse_depth_delta, parse_rest_depth_snapshot
from direction_engine_v3.adapters.chainlink import (
    PolyBoltCredentials,
    parse_polybolt_twap_frame,
    polybolt_auth_frame,
    polybolt_twap_subscribe_frame,
)
from direction_engine_v3.adapters.polymarket import parse_fee_rate
from direction_engine_v3.domain import Asset, Horizon, OutcomeSide
from direction_engine_v3.evaluation.five_minute_burn_in import (
    FiveMinBurnInPolicy,
    _read_corpus_5m_stats,
    run_5m_burn_in_audit,
)
from direction_engine_v3.evaluation.five_minute_trainer import _extract_two_sided_valuation
from direction_engine_v3.evaluation.sol5m_go_no_go import (
    P23Example,
    _bootstrap_uncertainty,
    _extract_executable_cost,
)
from direction_engine_v3.evaluation.sol5m_prospective import run_sol5m_prospective_evaluation
from direction_engine_v3.features import DIRECTIONAL_FEATURE_SCHEMA_V2
from direction_engine_v3.market_data import MarketDataSchemaError
from direction_engine_v3.market_data.binance_runtime import BinanceLocalOrderBook
from direction_engine_v3.models import (
    FIVE_MIN_ARTIFACT_SCHEMA_VERSION,
    ModelExecutionPermission,
    ModelGovernanceState,
    ModelPromotionRecord,
    compute_v2_artifact_checksum,
    save_promotion_record,
)
from direction_engine_v3.pricing import LiquidityRole, quote_fee
from direction_engine_v3.settlement.official import (
    DirectionalCheckpointLabeler,
    OfficialSettlementResult,
    OfficialSettlementStatus,
)
from direction_engine_v3.storage import SQLiteDirectionalCorpusRepository, SQLitePaperRepository
from direction_engine_v3.storage.directional_corpus import (
    REQUIRED_SIGNAL_FEATURES_V2,
    SOL5M_PROSPECTIVE_EVIDENCE_SCHEMA_VERSION,
)
from tests.unit.test_audit_wave5_execution_risk import (
    OBS_TIME,
    WINDOW_END,
    _book,
    _fee,
    _make_daemon,
    _state,
    _SteppingClock,
)

T0 = datetime(2026, 11, 30, 5, 46, 0, tzinfo=UTC)


# ---------------------------------------------------------------------------
# F01: Delayed REST snapshot must NOT roll back synchronized local book
# ---------------------------------------------------------------------------


def test_f01_delayed_rest_snapshot_does_not_rollback_synchronized_ws_book() -> None:
    book = BinanceLocalOrderBook(Asset.BTC)
    snap_100 = parse_rest_depth_snapshot(
        {
            "lastUpdateId": 100,
            "bids": [["90000.00", "2.0"]],
            "asks": [["90010.00", "2.0"]],
        },
        asset=Asset.BTC,
        recv_ts=T0,
        normalized_ts=T0,
        recv_monotonic_ns=100,
    )
    top_100, _ = book.apply_snapshot(snap_100)
    assert top_100 is not None
    assert book.is_synchronized is True
    assert book.last_update_id == 100

    delta_101 = parse_depth_delta(
        {
            "e": "depthUpdate",
            "E": int((T0 + timedelta(milliseconds=100)).timestamp() * 1000),
            "s": "BTCUSDT",
            "U": 101,
            "u": 101,
            "b": [["90005.00", "3.0"]],
            "a": [["90008.00", "3.0"]],
        },
        asset=Asset.BTC,
        recv_ts=T0 + timedelta(milliseconds=100),
        normalized_ts=T0 + timedelta(milliseconds=100),
        recv_monotonic_ns=200,
    )
    top_101, _ = book.apply_delta(delta_101)
    assert top_101 is not None
    assert book.last_update_id == 101
    assert top_101.bid_price == Decimal("90005.00")
    assert top_101.ask_price == Decimal("90008.00")

    # Delayed REST snapshot 100 arrives after WS update 101 -> MUST be ignored!
    delayed_top, delayed_l5 = book.apply_snapshot(snap_100)
    assert delayed_top is None
    assert delayed_l5 is None
    assert book.is_synchronized is True
    assert book.last_update_id == 101
    assert book.stale_snapshots_ignored == 1

    # Subsequent WS delta 102 still applies cleanly on top of 101 (proving book did not roll back)
    delta_102 = parse_depth_delta(
        {
            "e": "depthUpdate",
            "E": int((T0 + timedelta(milliseconds=200)).timestamp() * 1000),
            "s": "BTCUSDT",
            "U": 102,
            "u": 102,
            "b": [["90006.00", "4.0"]],
            "a": [],
        },
        asset=Asset.BTC,
        recv_ts=T0 + timedelta(milliseconds=200),
        normalized_ts=T0 + timedelta(milliseconds=200),
        recv_monotonic_ns=300,
    )
    top_102, _ = book.apply_delta(delta_102)
    assert top_102 is not None
    assert book.last_update_id == 102
    assert top_102.bid_price == Decimal("90006.00")
    assert top_102.ask_price == Decimal("90008.00")


# ---------------------------------------------------------------------------
# F15: Transient CLOB_CONDITION_NOT_FOUND retries instead of TERMINAL_VOID
# ---------------------------------------------------------------------------


def test_f15_transient_clob_condition_not_found_retries_and_labels_next_day(
    tmp_path: Path,
) -> None:
    import asyncio

    corpus = SQLiteDirectionalCorpusRepository(tmp_path / "corpus.sqlite3")
    paper = SQLitePaperRepository(tmp_path / "paper.sqlite3")
    corpus.initialize()
    paper.initialize()

    window_end = T0 - timedelta(minutes=10)
    corpus.save_checkpoint_observation(
        checkpoint_id="cp-f15-1",
        asset=Asset.BTC,
        horizon=Horizon.FIVE_MINUTES,
        condition_id="cond-transient-404",
        checkpoint_target_tte_seconds=60,
        feature_schema_version=DIRECTIONAL_FEATURE_SCHEMA_V2,
        observed_at=window_end - timedelta(seconds=60),
        actual_tte_seconds=60,
        payload={
            "market_id": "mkt-transient-404",
            "window_end": window_end.isoformat(),
        },
    )

    class _Clock:
        def __init__(self, now: datetime) -> None:
            self.now = now

        def utc_now(self) -> datetime:
            return self.now

    class _ToggleResolver:
        def __init__(self) -> None:
            self.calls = 0
            self.resolved = False

        async def resolve(
            self,
            *,
            condition_id: str,
            asset: Asset,
            horizon: Horizon,
            expected_market_id: str | None = None,
        ) -> OfficialSettlementResult:
            self.calls += 1
            if not self.resolved:
                return OfficialSettlementResult(
                    status=OfficialSettlementStatus.SETTLEMENT_BLOCKED,
                    market_id=expected_market_id or "",
                    condition_id=condition_id,
                    asset=asset,
                    horizon=horizon,
                    winning_side=None,
                    settlement_source_kind="OFFICIAL",
                    source="POLYMARKET_CLOB",
                    resolved_at=None,
                    observed_at=clock.utc_now(),
                    evidence_hash="hash-transient-miss",
                    reason="CLOB_CONDITION_NOT_FOUND",
                    evidence={},
                )
            return OfficialSettlementResult(
                status=OfficialSettlementStatus.SETTLED,
                market_id=expected_market_id or "",
                condition_id=condition_id,
                asset=asset,
                horizon=horizon,
                winning_side=OutcomeSide.UP,
                settlement_source_kind="OFFICIAL",
                source="POLYMARKET_CLOB",
                resolved_at=window_end + timedelta(seconds=5),
                observed_at=clock.utc_now(),
                evidence_hash="hash-resolved-up",
                reason="OFFICIAL_SETTLED",
                evidence={},
            )

    clock = _Clock(T0)
    resolver = _ToggleResolver()
    labeler = DirectionalCheckpointLabeler(
        corpus_repository=corpus,
        paper_repository=paper,
        resolver=resolver,  # type: ignore[arg-type]
        clock=clock,
    )

    # Pass 1: transient CLOB_CONDITION_NOT_FOUND -> retryable backoff, NOT TERMINAL_VOID
    first_summary = asyncio.run(labeler.run_once())
    assert first_summary["corpus_label_conditions_terminal"] == 0
    assert first_summary["corpus_label_conditions_blocked"] == 1
    assert resolver.calls == 1

    # Pass 2: 1 day later, CLOB returns SETTLED -> MUST retry and attach official label!
    resolver.resolved = True
    clock.now = T0 + timedelta(days=1)
    second_summary = asyncio.run(labeler.run_once())
    assert resolver.calls == 2
    assert second_summary["corpus_label_conditions_resolved"] == 1
    stored = corpus.get_checkpoint("cp-f15-1")
    assert stored is not None
    assert stored.outcome_attached is True


# ---------------------------------------------------------------------------
# F03 & F04: Burn-in missing CLOB coverage, wrong checkpoint policy, future trade
# ---------------------------------------------------------------------------


def _seed_burn_in_env(
    tmp_path: Path,
    *,
    benchmarks: dict[str, object],
    trade_overrides: list[dict[str, object]],
) -> tuple[Path, Path, Path]:
    data_dir = tmp_path / "data"
    art_dir = tmp_path / "artifacts"
    data_dir.mkdir()
    art_dir.mkdir()
    corpus = SQLiteDirectionalCorpusRepository(data_dir / "directional_corpus.sqlite3")
    paper = SQLitePaperRepository(data_dir / "paper.sqlite3")
    corpus.initialize()
    paper.initialize()

    trained_through = T0 - timedelta(hours=2)
    promoted_at = T0 - timedelta(hours=1)
    art_payload: dict[str, object] = {
        "artifact_schema_version": FIVE_MIN_ARTIFACT_SCHEMA_VERSION,
        "model_id": "FIVE_MIN_BTC_60S_L2_LOGISTIC",
        "asset": "BTC",
        "horizon": "5m",
        "feature_schema_version": DIRECTIONAL_FEATURE_SCHEMA_V2,
        "selected_checkpoint": 60,
        "checkpoint_tolerance_seconds": 12.0,
        "selected_regularization": "strong",
        "l2_penalty": 0.3,
        "dataset": {
            "asset": "BTC",
            "horizon": "5m",
            "unique_conditions": 180,
            "latest": trained_through.isoformat(),
            "checkpoint_counts": {"60": 180},
        },
        "model": {
            "family": "L2_LOGISTIC",
            "feature_names": ["ptb_normalized_distance"],
            "coefficients": [0.5],
            "intercept": 0.0,
            "phi_weight": None,
            "scaler": {"means": [0.0], "scales": [0.01]},
            "platt_calibrator": None,
        },
        "decision_policy": {
            "min_net_edge": 0.03,
            "uncertainty_buffer": 0.01,
            "selection_rule": "argmax_two_sided_net_edge_with_abstain",
        },
        "benchmarks": benchmarks,
        "go_no_go": {
            "verdict": "GO",
            "marker": "FIVE_MIN_BTC_GO",
            "failed_gates": [],
            "gate_table": [],
        },
        "artifact_status": "RESEARCH_ONLY",
        "execution_permission": "NONE",
        "real_order_submission": False,
    }
    checksum = compute_v2_artifact_checksum(art_payload)
    art_payload["artifact_checksum"] = checksum
    art_path = art_dir / "btc_5m_v2_artifact.json"
    art_path.write_text(json.dumps(art_payload), encoding="utf-8")

    promo_path = art_dir / "promotions.json"
    save_promotion_record(
        promo_path,
        ModelPromotionRecord(
            promotion_id="promo-btc-r2",
            asset=Asset.BTC,
            horizon=Horizon.FIVE_MINUTES,
            model_id="FIVE_MIN_BTC_60S_L2_LOGISTIC",
            artifact_checksum=checksum,
            artifact_path=str(art_path),
            state=ModelGovernanceState.LIMITED_PAPER,
            execution_permission=ModelExecutionPermission.LIMITED_PAPER,
            promoted_at=promoted_at,
            promoted_by="quant-op",
            go_verdict="GO",
            reason="ROUND2_TEST",
        ),
    )

    for idx in range(5):
        obs = T0 - timedelta(minutes=30 - idx)
        corpus.save_checkpoint_observation(
            checkpoint_id=f"cp-r2-{idx}",
            asset=Asset.BTC,
            horizon=Horizon.FIVE_MINUTES,
            condition_id=f"cond-r2-{idx}",
            checkpoint_target_tte_seconds=60,
            feature_schema_version=DIRECTIONAL_FEATURE_SCHEMA_V2,
            observed_at=obs,
            actual_tte_seconds=60,
            payload={
                "valuation_pricing": {
                    "up_all_in_cost": 0.45,
                    "down_all_in_cost": 0.56,
                    "up_fill_fraction": 1.0,
                    "down_fill_fraction": 1.0,
                }
            },
        )
        corpus.attach_verified_outcome_to_condition_once(
            condition_id=f"cond-r2-{idx}",
            outcome={"settlement_source_kind": "OFFICIAL", "outcome_up": idx % 2 == 0},
            official_resolved_at=obs + timedelta(seconds=60),
            attached_at=obs + timedelta(seconds=65),
        )

    for idx, override in enumerate(trade_overrides):
        t_obs = override.get("observed_at", T0 - timedelta(minutes=20 - idx))
        assert isinstance(t_obs, datetime)
        t_settle = override.get("settled_at", t_obs + timedelta(minutes=5))
        assert isinstance(t_settle, datetime)
        payload = {
            "model_version": "FIVE_MIN_BTC_60S_L2_LOGISTIC",
            "model_artifact_checksum": checksum,
            "promotion_id": "promo-btc-r2",
            "selected_checkpoint": 60,
            "checkpoint_tolerance_seconds": 12.0,
            "decision_policy": {
                "min_net_edge": "0.03",
                "uncertainty_buffer": "0.01",
                "target_checkpoint_seconds": "60",
                "checkpoint_tolerance_seconds": "12.0",
            },
            "decision_at": t_obs.isoformat(),
            "window_end": (t_obs + timedelta(seconds=60)).isoformat(),
            "p_up": "0.70",
            "stake": "1.00",
        }
        payload_extra = override.get("payload", {})
        if isinstance(payload_extra, dict):
            payload.update(payload_extra)
        paper.save_trade_snapshot(
            trade_id=f"trade-r2-{idx}",
            decision_id=f"dec-r2-{idx}",
            strategy="DIRECTIONAL_EDGE",
            asset="BTC",
            horizon="5m",
            condition_id=f"cond-t-{idx}",
            side="UP",
            status="SETTLED",
            observed_at=t_obs,
            payload=payload,
        )
        paper.save_settlement_once(
            settlement_id=f"settle-r2-{idx}",
            trade_id=f"trade-r2-{idx}",
            condition_id=f"cond-t-{idx}",
            official_winning_side="UP",
            selected_side="UP",
            settlement_source_kind="OFFICIAL",
            settlement_source="chainlink-btc-usd",
            official_resolved_at=t_settle,
            official_resolution_observed_at=t_settle,
            settled_at=t_settle,
            filled_shares=Decimal("2"),
            cost_basis_usdc=Decimal("1.00"),
            payout_usdc=Decimal("2.00"),
            realized_paper_pnl=Decimal("1.00"),
            win_loss="WIN",
            evidence_hash=f"ev-r2-{idx}",
            payload={},
        )

    return data_dir, art_dir, promo_path


def test_f04_missing_or_nan_clob_coverage_never_passes_go_paper_candidate(tmp_path: Path) -> None:
    policy = FiveMinBurnInPolicy(
        minimum_labeled_conditions=5,
        minimum_pricing_coverage=0.80,
        minimum_burn_in_trades=2,
    )
    # Missing matched_clob_count and NaN clob_coverage -> MUST be INSUFFICIENT_EVIDENCE
    data_dir, art_dir, promo_path = _seed_burn_in_env(
        tmp_path,
        benchmarks={
            "L2_LOGISTIC": {
                "brier": 0.18,
                "brier_skill_vs_clob": 0.10,
                "logloss_delta_vs_clob": -0.05,
                "clob_coverage": "NaN",
            },
            "CLOB_IMPLIED_PROB": {"brier": 0.20},
        },
        trade_overrides=[{}, {}],
    )
    report = run_5m_burn_in_audit(
        data_dir=data_dir,
        artifact_dir=art_dir,
        promotion_store_path=promo_path,
        policy=policy,
        now=T0,
    )
    btc = report.assets["BTC"]
    assert btc.verdict == "INSUFFICIENT_EVIDENCE"
    assert "V2_ARTIFACT_CLOB_COVERAGE_INSUFFICIENT" in btc.failed_gates


def test_f03_burn_in_excludes_wrong_checkpoint_policy_and_post_report_trades(
    tmp_path: Path,
) -> None:
    policy = FiveMinBurnInPolicy(
        minimum_labeled_conditions=5,
        minimum_pricing_coverage=0.80,
        minimum_burn_in_trades=2,
    )
    valid_benchmarks = {
        "L2_LOGISTIC": {
            "brier": 0.18,
            "brier_skill_vs_clob": 0.10,
            "logloss_delta_vs_clob": -0.05,
            "matched_clob_count": 50,
            "clob_coverage": 0.90,
        },
        "CLOB_IMPLIED_PROB": {"brier": 0.20},
    }
    data_dir, art_dir, promo_path = _seed_burn_in_env(
        tmp_path,
        benchmarks=valid_benchmarks,
        trade_overrides=[
            # Trade 0: wrong checkpoint policy (120s instead of 60s)
            {
                "payload": {
                    "selected_checkpoint": 120,
                    "decision_policy": {
                        "min_net_edge": "0.03",
                        "uncertainty_buffer": "0.01",
                        "target_checkpoint_seconds": "120",
                        "checkpoint_tolerance_seconds": "12.0",
                    },
                }
            },
            # Trade 1: decision_at AFTER report_now (T0 + 10m)
            {"observed_at": T0 + timedelta(minutes=10), "settled_at": T0 + timedelta(minutes=15)},
            # Trade 2: opened before T0, settled AFTER report_now (T0 + 2m)
            {"observed_at": T0 - timedelta(minutes=3), "settled_at": T0 + timedelta(minutes=2)},
        ],
    )
    report = run_5m_burn_in_audit(
        data_dir=data_dir,
        artifact_dir=art_dir,
        promotion_store_path=promo_path,
        policy=policy,
        now=T0,
    )
    btc = report.assets["BTC"]
    assert btc.settled_trade_count == 0
    assert btc.excluded_trade_count == 3
    assert btc.excluded_trade_reasons["CHECKPOINT_POLICY_MISMATCH"] == 1
    assert btc.excluded_trade_reasons["AFTER_REPORT_TIMESTAMP"] == 1
    assert btc.excluded_trade_reasons["SETTLED_AFTER_REPORT_TIMESTAMP"] == 1
    assert btc.verdict == "INSUFFICIENT_EVIDENCE"


# ---------------------------------------------------------------------------
# F05 & F08: Submit-time book age (16s > 15s), fee age (31s > 30s), TTE (47s < 48s)
# ---------------------------------------------------------------------------


def test_f05_daemon_rejects_16s_book_and_31s_fee_at_submit_time(tmp_path: Path) -> None:
    # Case 1: Book is 14s old at entry_checked_at (<= 15s), then 16s old at submitted_at (> 15s)
    t_entry = OBS_TIME
    t_submit_book_stale = OBS_TIME + timedelta(seconds=2)
    clock_book = _SteppingClock([t_entry, t_submit_book_stale, t_submit_book_stale])
    book_dir = tmp_path / "book16"
    book_dir.mkdir()
    daemon_b, paper_b, disc_b = _make_daemon(book_dir, clock=clock_book)
    book_14s = _book(
        "down-tok",
        bids=(("0.23", "20"),),
        asks=(("0.25", "20"),),
        book_ts=OBS_TIME - timedelta(seconds=14),
    )
    _, traded_b = daemon_b._evaluate_directional(
        _state(disc_b, down_book=book_14s),
        cycle_id="cycle-f05-book16",
    )
    assert traded_b is False
    assert paper_b.trades() == ()
    assert any("STALE_BOOK_OR_FEE_BEFORE_SUBMIT" in a.reason for a in paper_b.abstains())

    # Case 2: Fee is 29s old at entry_checked_at (<= 30s), then 31s old at submitted_at (> 30s)
    t_submit_fee_stale = OBS_TIME + timedelta(seconds=2)
    clock_fee = _SteppingClock([t_entry, t_submit_fee_stale, t_submit_fee_stale])
    fee_dir = tmp_path / "fee31"
    fee_dir.mkdir()
    daemon_f, paper_f, disc_f = _make_daemon(fee_dir, clock=clock_fee)
    fee_29s = _fee(fee_ts=OBS_TIME - timedelta(seconds=29))
    _, traded_f = daemon_f._evaluate_directional(
        _state(disc_f, fee=fee_29s),
        cycle_id="cycle-f05-fee31",
    )
    assert traded_f is False
    assert paper_f.trades() == ()
    assert any("STALE_BOOK_OR_FEE_BEFORE_SUBMIT" in a.reason for a in paper_f.abstains())


def test_f08_daemon_rejects_submit_time_tte_drift_below_checkpoint_lower_bound(
    tmp_path: Path,
) -> None:
    # Artifact checkpoint is 60s +/- 12s -> allowed range [48s, 72s].
    # Observation at TTE = 49s (valid), entry at TTE = 48.5s (valid), submit at TTE = 47s (< 48s)!
    obs_49s = WINDOW_END - timedelta(seconds=49)
    entry_48_5s = WINDOW_END - timedelta(milliseconds=48_500)
    submit_47s = WINDOW_END - timedelta(seconds=47)
    clock = _SteppingClock([entry_48_5s, submit_47s, submit_47s])
    daemon, paper, discovery = _make_daemon(tmp_path, clock=clock)
    st = _state(
        discovery,
        up_book=_book("up-tok", bids=(("0.71", "20"),), asks=(("0.72", "20"),), book_ts=obs_49s),
        down_book=_book(
            "down-tok", bids=(("0.23", "20"),), asks=(("0.25", "20"),), book_ts=obs_49s
        ),
        fee=_fee(fee_ts=obs_49s),
        observed_at=obs_49s,
    )

    _, traded = daemon._evaluate_directional(st, cycle_id="cycle-f08-tte47")

    assert traded is False
    assert paper.trades() == ()
    assert any(
        "CHECKPOINT_WINDOW_MISMATCH_BEFORE_SUBMIT" in a.reason for a in paper.abstains()
    )


# ---------------------------------------------------------------------------
# F16: Readiness report & training_ready_records reject features 1h after observed_at
# ---------------------------------------------------------------------------


def test_f16_readiness_report_blocks_features_one_hour_after_observed_at(tmp_path: Path) -> None:
    corpus = SQLiteDirectionalCorpusRepository(tmp_path / "corpus.sqlite3")
    corpus.initialize()
    future_ts = T0 + timedelta(hours=1)
    for idx in range(2):
        cid = f"cond-f16-{idx}"
        payload = {
            "feature_vector": {
                "market_id": f"mkt-f16-{idx}",
                "asset": "BTC",
                "horizon": "5m",
                "feature_set_version": DIRECTIONAL_FEATURE_SCHEMA_V2,
                # Both generated_at and source_ts are 1 hour AFTER observed_at!
                "generated_at": future_ts.isoformat(),
                "features": [
                    {
                        "name": name,
                        "value": str(0.01 * (idx + 1)),
                        "source": "BINANCE_EXTERNAL_FEATURES",
                        "source_ts": future_ts.isoformat(),
                    }
                    for name in sorted(REQUIRED_SIGNAL_FEATURES_V2)
                ],
            },
            "price_to_beat": {
                "condition_id": cid,
                "persistence_id": f"ptb-{idx}",
                "value": "90000",
            },
        }
        corpus.save_pre_outcome(
            record_id=f"rec-f16-{idx}",
            asset=Asset.BTC,
            horizon=Horizon.FIVE_MINUTES,
            condition_id=cid,
            observed_at=T0,
            payload=payload,
        )
        corpus.attach_verified_outcome_once(
            record_id=f"rec-f16-{idx}",
            outcome={"settlement_source_kind": "OFFICIAL", "outcome_up": idx == 0},
            attached_at=T0 + timedelta(minutes=5),
        )
        corpus.save_checkpoint_observation(
            checkpoint_id=f"cp-f16-{idx}",
            asset=Asset.BTC,
            horizon=Horizon.FIVE_MINUTES,
            condition_id=cid,
            checkpoint_target_tte_seconds=60,
            feature_schema_version=DIRECTIONAL_FEATURE_SCHEMA_V2,
            observed_at=T0,
            actual_tte_seconds=60,
            payload=payload,
        )
        corpus.attach_verified_outcome_to_condition_once(
            condition_id=cid,
            outcome={"settlement_source_kind": "OFFICIAL", "outcome_up": idx == 0},
            official_resolved_at=T0 + timedelta(minutes=5),
            attached_at=T0 + timedelta(minutes=6),
        )

    assert corpus.training_ready_records(asset=Asset.BTC, horizon=Horizon.FIVE_MINUTES) == ()
    quality = corpus.checkpoint_quality_report()
    assert int(str(quality["future_timestamp_violations"])) > 0
    readiness = corpus.training_readiness_report(now=T0 + timedelta(minutes=10))
    buckets = readiness["buckets"]
    assert isinstance(buckets, list)
    btc_bucket = next(
        b for b in buckets if isinstance(b, dict) and b["asset"] == "BTC" and b["horizon"] == "5m"
    )
    assert btc_bucket["future_timestamp_violations"] > 0
    assert btc_bucket["readiness_state"] == "DATA_INTEGRITY_BLOCKED"
    assert "DATA_INTEGRITY_BLOCKED" in btc_bucket["all_failed_gates"]


# ---------------------------------------------------------------------------
# EXTRA-1: Missing or NaN fill_fraction rejected in all offline evaluators
# ---------------------------------------------------------------------------


def test_extra1_missing_and_nan_fill_fraction_rejected_everywhere(tmp_path: Path) -> None:
    # 1. five_minute_trainer
    assert (
        _extract_two_sided_valuation(
            {"valuation_pricing": {"up_all_in_cost": 0.45, "down_all_in_cost": 0.55}}
        ).both_sides_priced
        is False
    )
    assert (
        _extract_two_sided_valuation(
            {
                "valuation_pricing": {
                    "up_all_in_cost": 0.45,
                    "down_all_in_cost": 0.55,
                    "up_fill_fraction": "NaN",
                    "down_fill_fraction": 1.0,
                }
            }
        ).both_sides_priced
        is False
    )
    assert (
        _extract_two_sided_valuation(
            {
                "valuation_pricing": {
                    "up_all_in_cost": 0.45,
                    "down_all_in_cost": 0.55,
                    "up_fill_fraction": 1.0,
                    "down_fill_fraction": 1.0,
                }
            }
        ).both_sides_priced
        is True
    )

    # 2. sol5m_go_no_go
    assert _extract_executable_cost({"all_in_cost_per_share": 0.45}) is None
    assert _extract_executable_cost({"all_in_cost_per_share": 0.45, "fill_fraction": "NaN"}) is None
    assert (
        _extract_executable_cost({"all_in_cost_per_share": 0.45, "fill_fraction": math.nan}) is None
    )
    assert _extract_executable_cost({"all_in_cost_per_share": 0.45, "fill_fraction": 1.0}) == 0.45

    # 3. five_minute_burn_in & sol5m_prospective
    corpus_path = tmp_path / "corpus_extra1.sqlite3"
    corpus = SQLiteDirectionalCorpusRepository(corpus_path)
    corpus.initialize()
    corpus.save_checkpoint_observation(
        checkpoint_id="cp-missing-ff",
        asset=Asset.BTC,
        horizon=Horizon.FIVE_MINUTES,
        condition_id="cond-missing-ff",
        checkpoint_target_tte_seconds=60,
        feature_schema_version=DIRECTIONAL_FEATURE_SCHEMA_V2,
        observed_at=T0,
        actual_tte_seconds=60,
        payload={"valuation_pricing": {"up_all_in_cost": 0.45, "down_all_in_cost": 0.55}},
    )
    corpus.save_checkpoint_observation(
        checkpoint_id="cp-nan-ff",
        asset=Asset.BTC,
        horizon=Horizon.FIVE_MINUTES,
        condition_id="cond-nan-ff",
        checkpoint_target_tte_seconds=60,
        feature_schema_version=DIRECTIONAL_FEATURE_SCHEMA_V2,
        observed_at=T0 + timedelta(seconds=1),
        actual_tte_seconds=60,
        payload={
            "valuation_pricing": {
                "up_all_in_cost": 0.45,
                "down_all_in_cost": 0.55,
                "up_fill_fraction": "NaN",
                "down_fill_fraction": 1.0,
            }
        },
    )
    stats = _read_corpus_5m_stats(corpus_path)
    assert stats["BTC"]["pricing_coverage"] == 0.0

    corpus.save_sol5m_prospective_evidence(
        evidence_id="ev-nan-ff",
        condition_id="cond-prosp-nan",
        market_id="mkt-prosp-nan",
        checkpoint_target_tte_seconds=45,
        evidence_schema_version=SOL5M_PROSPECTIVE_EVIDENCE_SCHEMA_VERSION,
        feature_schema_version=DIRECTIONAL_FEATURE_SCHEMA_V2,
        model_id="sol5m-model",
        model_artifact_checksum="abc",
        observed_at=T0,
        actual_tte_seconds=45,
        predicted_side="UP",
        raw_model_probability=0.60,
        calibrated_probability=0.60,
        selected_probability=0.60,
        selected_side_executable_cost=0.45,
        up_executable_cost=0.45,
        down_executable_cost=0.55,
        pricing_status="CHECKPOINT_EXECUTABLE_PRICING_READY",
        prediction_status="VALID",
        prediction_failure_reason=None,
        pricing_failure_reason=None,
        label_status="UNLABELED",
        economic_eligible=True,
        valid_capture_start=T0,
        timing_status="CHECKPOINT_45S_WITHIN_TOLERANCE",
        payload={"pricing_diagnostics": {"up": {"fill_fraction": "NaN"}, "down": {}}},
    )
    corpus.attach_verified_outcome_to_condition_once(
        condition_id="cond-prosp-nan",
        outcome={"settlement_source_kind": "OFFICIAL", "outcome_up": True},
        official_resolved_at=T0 + timedelta(minutes=5),
        attached_at=T0 + timedelta(minutes=6),
    )
    prosp = run_sol5m_prospective_evaluation(corpus_path)
    assert prosp.labeled_unique_conditions == 1
    assert prosp.priced_labeled_conditions == 0


# ---------------------------------------------------------------------------
# F17: PolyBolt post-2026-11-30 schema (provider + redacted chainlink_api_key)
# ---------------------------------------------------------------------------


def test_f17_polybolt_post_nov30_auth_chainlink_api_key_and_provider_filter() -> None:
    # Default 3-key CLOB L2 auth works (live-verified against wss://ws-live-v2.polymarket.com/ws)
    # and omits chainlink_api_key when not configured, while strict mode fails closed.
    creds_without_cl = PolyBoltCredentials("k-secret", "s-secret", "p-secret")
    auth_without_cl = polybolt_auth_frame(creds_without_cl)
    assert auth_without_cl["op"] == "auth"
    assert "chainlink_api_key" not in auth_without_cl
    with pytest.raises(ValueError, match="chainlink_api_key"):
        polybolt_auth_frame(creds_without_cl, require_chainlink_api_key=True)

    three_key_env = {
        "POLYBOLT_API_KEY": "k",
        "POLYBOLT_API_SECRET": "s",
        "POLYBOLT_API_PASSPHRASE": "p",
    }
    parsed_three = PolyBoltCredentials.from_env(three_key_env)
    assert parsed_three is not None
    assert parsed_three.chainlink_api_key is None
    assert (
        PolyBoltCredentials.from_env(three_key_env, require_chainlink_api_key=True)
        is None
    )

    # With chainlink_api_key: included in auth frame and redacted from repr/str
    creds = PolyBoltCredentials.from_env(
        {
            "POLYBOLT_API_KEY": "clob-key-1",
            "POLYBOLT_API_SECRET": "clob-secret-1",
            "POLYBOLT_API_PASSPHRASE": "clob-pass-1",
            "POLYBOLT_CHAINLINK_API_KEY": "cl-key-super-secret",
        }
    )
    assert creds is not None
    assert "cl-key-super-secret" not in repr(creds)
    assert "cl-key-super-secret" not in str(creds)
    auth = polybolt_auth_frame(creds)
    assert auth["op"] == "auth"
    assert isinstance(auth["auth"], dict)
    assert auth["chainlink_api_key"] == "cl-key-super-secret"
    assert "chainlink_api_key" not in auth["auth"]

    # Subscribe filter MUST send "provider": "chainlink" (not "source")
    sub = polybolt_twap_subscribe_frame([Asset.BTC, Asset.ETH])
    subs = sub["subscriptions"]
    assert isinstance(subs, list) and len(subs) == 2
    for item in subs:
        flt = item["filter"]
        assert flt["provider"] == "chainlink"
        assert "source" not in flt

    # Parser accepts canonical "provider": "chainlink" and rejects conflicting provider/source
    good_frame = {
        "v": 1,
        "channel": "price.crypto.twap",
        "seq": 1,
        "ts": int(T0.timestamp() * 1000),
        "payload": {
            "symbol": "btcusd",
            "provider": "chainlink",
            "window_seconds": 60,
            "timestamp": int(T0.timestamp() * 1000),
            "full_accuracy_value": "91234.5678",
            "value": 91234.57,
        },
    }
    parsed = parse_polybolt_twap_frame(
        good_frame, recv_ts=T0, normalized_ts=T0, recv_monotonic_ns=1
    )
    assert parsed.source_provider == "chainlink"
    assert parsed.twaps[0].value == Decimal("91234.5678")

    conflict_frame = {
        **good_frame,
        "payload": {**good_frame["payload"], "source": "pyth"},
    }
    with pytest.raises(MarketDataSchemaError, match="conflict"):
        parse_polybolt_twap_frame(
            conflict_frame, recv_ts=T0, normalized_ts=T0, recv_monotonic_ns=2
        )


# ---------------------------------------------------------------------------
# F02: Polymarket post-2026-11-20 crypto fee cut (BTC 5m/15m=0.05, others=0.01)
# ---------------------------------------------------------------------------


def test_f02_polymarket_post_nov20_2026_crypto_fee_schedule() -> None:
    # BTC 5m and BTC 15m -> 0.05
    for horizon in (Horizon.FIVE_MINUTES, Horizon.FIFTEEN_MINUTES):
        sched = parse_fee_rate(
            {"base_fee": 1000},
            condition_id="cond-btc",
            token_id="tok-btc",
            expected_token_id="tok-btc",
            recv_ts=T0,
            normalized_ts=T0,
            recv_monotonic_ns=1,
            dynamic_crypto_curve=True,
            asset=Asset.BTC,
            horizon=horizon,
        )
        assert sched.rate == Decimal("0.05")
        assert sched.exponent == Decimal("1")
        q = quote_fee(
            sched, quantity=Decimal("100"), price=Decimal("0.50"), role=LiquidityRole.TAKER
        )
        assert q.fee_usdc == Decimal("1.25")

    # ETH/SOL/XRP (5m/15m/1h) and BTC 1h -> 0.01
    for asset, horizon in (
        (Asset.ETH, Horizon.FIVE_MINUTES),
        (Asset.SOL, Horizon.FIVE_MINUTES),
        (Asset.XRP, Horizon.FIFTEEN_MINUTES),
        (Asset.BTC, Horizon.ONE_HOUR),
    ):
        sched = parse_fee_rate(
            {"base_fee": 1000},
            condition_id=f"cond-{asset.value}-{horizon.value}",
            token_id="tok",
            expected_token_id="tok",
            recv_ts=T0,
            normalized_ts=T0,
            recv_monotonic_ns=1,
            dynamic_crypto_curve=True,
            asset=asset,
            horizon=horizon,
        )
        assert sched.rate == Decimal("0.01")
        assert sched.exponent == Decimal("1")
        q = quote_fee(
            sched, quantity=Decimal("100"), price=Decimal("0.50"), role=LiquidityRole.TAKER
        )
        assert q.fee_usdc == Decimal("0.25")

    # Missing asset or horizon on post-Nov-20 date MUST fail closed (never silently pick 0.072)
    with pytest.raises(MarketDataSchemaError, match="asset and horizon are required"):
        parse_fee_rate(
            {"base_fee": 1000},
            condition_id="cond-missing",
            token_id="tok",
            expected_token_id="tok",
            recv_ts=T0,
            normalized_ts=T0,
            recv_monotonic_ns=1,
            dynamic_crypto_curve=True,
        )


# ---------------------------------------------------------------------------
# F10-SOL: Legacy SOL bootstrap must not collapse at power-of-2 sample size (n=16)
# ---------------------------------------------------------------------------


def test_f10_sol_legacy_bootstrap_non_collapsing_for_power_of_two_sample() -> None:
    examples = tuple(
        P23Example(
            checkpoint_id=f"cp-sol-{i}",
            condition_id=f"cond-sol-{i:02d}",
            target=45,
            observed_at=T0 + timedelta(minutes=5 * i),
            features=(0.01 * (i + 1),),
            outcome_up=(i % 2 == 0),
            executable_cost=0.45,
        )
        for i in range(16)
    )
    probs = tuple(0.65 if i % 2 == 0 else 0.60 for i in range(16))

    first = _bootstrap_uncertainty(examples, probs)
    second = _bootstrap_uncertainty(examples, probs)

    assert first == second
    assert first.status == "OK"
    assert first.after_cost_ev_p05 is not None
    assert first.after_cost_ev_p95 is not None
    assert first.replay_pnl_p05 is not None
    assert first.replay_pnl_p95 is not None
    assert first.after_cost_ev_p95 > first.after_cost_ev_p05
    assert first.replay_pnl_p95 > first.replay_pnl_p05
