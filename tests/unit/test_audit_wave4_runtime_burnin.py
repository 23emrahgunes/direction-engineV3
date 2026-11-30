"""Audit remediation tests for Wave 4: F03 (Attribution), F04 (Fail-Closed), F08 (Checkpoint)."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from direction_engine_v3.domain import (
    Asset,
    DecisionAction,
    FeatureValue,
    FeatureVector,
    Horizon,
    Market,
    MarketToken,
    OfficialReference,
    OrderSide,
    OutcomeSide,
    ProbabilityForecast,
    ProxyReference,
)
from direction_engine_v3.evaluation import FiveMinBurnInPolicy, run_5m_burn_in_audit
from direction_engine_v3.features import DIRECTIONAL_FEATURE_SCHEMA_V2
from direction_engine_v3.market_data import (
    DataSource,
    EventLineage,
    FeeSchedule,
    MarketBucket,
    MarketDiscovery,
    PolymarketBook,
    PolymarketLevel,
    PriceToBeatRecord,
    SettlementMetadata,
    SettlementMethod,
)
from direction_engine_v3.models import (
    FIVE_MIN_ARTIFACT_SCHEMA_VERSION,
    CalibrationReadiness,
    ModelExecutionPermission,
    ModelGovernanceState,
    ModelPromotionRecord,
    compute_v2_artifact_checksum,
    load_verified_5m_artifact,
    save_promotion_record,
)
from direction_engine_v3.pricing import LiquidityRole, PricingPolicy, simulate_depth
from direction_engine_v3.shadow.daemon import (
    ShadowDaemon,
    ShadowMarketState,
    new_evidence_window,
)
from direction_engine_v3.shadow.storage import SQLiteShadowRepository
from direction_engine_v3.storage import SQLiteDirectionalCorpusRepository, SQLitePaperRepository
from direction_engine_v3.strategies.directional import DirectionalPolicy, assess_directional_edge

TRAINED_THROUGH = datetime(2026, 7, 1, 12, 0, tzinfo=UTC)
WINDOW_START = datetime(2026, 7, 10, 12, 0, tzinfo=UTC)
WINDOW_END = WINDOW_START + timedelta(minutes=5)


class _StaticClock:
    def __init__(self, now: datetime) -> None:
        self._now = now
        self._mono = 10

    def utc_now(self) -> datetime:
        return self._now

    def monotonic_ns(self) -> int:
        self._mono += 1
        return self._mono


def _write_v2_artifact(
    art_dir: Path,
    *,
    asset: Asset = Asset.BTC,
    selected_checkpoint: int = 60,
    checkpoint_tolerance_seconds: float = 12.0,
    min_net_edge: float = 0.05,
    uncertainty_buffer: float = 0.02,
    include_clob_benchmark: bool = True,
    intercept: float = 1.6,
) -> tuple[Path, dict[str, object]]:
    benchmarks: dict[str, object]
    if include_clob_benchmark:
        benchmarks = {
            "CLOB_IMPLIED_PROB": {"brier": 0.18, "log_loss": 0.54},
            "L2_LOGISTIC": {
                "brier": 0.14,
                "log_loss": 0.45,
                "brier_skill_vs_clob": 0.22,
                "logloss_delta_vs_clob": -0.09,
                "matched_clob_count": 30,
                "clob_coverage": 1.0,
                "realized_after_cost_ev": 0.08,
            },
        }
    else:
        benchmarks = {
            "L2_LOGISTIC": {
                "brier": 0.14,
                "log_loss": 0.45,
                "brier_skill_vs_clob": None,
                "logloss_delta_vs_clob": None,
                "realized_after_cost_ev": 0.08,
            }
        }
    payload: dict[str, object] = {
        "artifact_schema_version": FIVE_MIN_ARTIFACT_SCHEMA_VERSION,
        "model_id": f"FIVE_MIN_{asset.value}_{selected_checkpoint}S_L2_LOGISTIC",
        "asset": asset.value,
        "horizon": "5m",
        "feature_schema_version": DIRECTIONAL_FEATURE_SCHEMA_V2,
        "selected_checkpoint": selected_checkpoint,
        "checkpoint_tolerance_seconds": checkpoint_tolerance_seconds,
        "selected_regularization": "strong",
        "l2_penalty": 0.3,
        "dataset": {
            "asset": asset.value,
            "horizon": "5m",
            "unique_conditions": 180,
            "latest": TRAINED_THROUGH.isoformat(),
            "checkpoint_counts": {str(selected_checkpoint): 180},
        },
        "model": {
            "family": "L2_LOGISTIC",
            "feature_names": ["ptb_normalized_distance"],
            "coefficients": [1.5],
            "intercept": intercept,
            "phi_weight": None,
            "scaler": {"means": [0.0], "scales": [0.002]},
            "platt_calibrator": None,
        },
        "decision_policy": {
            "min_net_edge": min_net_edge,
            "uncertainty_buffer": uncertainty_buffer,
            "checkpoint_tolerance_seconds": checkpoint_tolerance_seconds,
            "selection_rule": "argmax_two_sided_net_edge_with_abstain",
        },
        "benchmarks": benchmarks,
        "go_no_go": {
            "verdict": "GO",
            "marker": f"FIVE_MIN_{asset.value}_GO",
            "failed_gates": [],
            "gate_table": [],
        },
        "artifact_status": "RESEARCH_ONLY",
        "execution_permission": "NONE",
        "real_order_submission": False,
    }
    payload["artifact_checksum"] = compute_v2_artifact_checksum(payload)
    path = art_dir / f"{asset.value.lower()}_5m_v2_artifact.json"
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return path, payload


def _seed_v2_corpus(repo: SQLiteDirectionalCorpusRepository, *, asset: Asset, count: int) -> None:
    base_ts = datetime(2026, 7, 5, 0, 0, tzinfo=UTC)
    for idx in range(count):
        cond_id = f"{asset.value.lower()}-w4-{idx:03d}"
        ts = base_ts + timedelta(minutes=5 * idx)
        repo.save_checkpoint_observation(
            checkpoint_id=f"{cond_id}-60s",
            asset=asset,
            horizon=Horizon.FIVE_MINUTES,
            condition_id=cond_id,
            checkpoint_target_tte_seconds=60,
            feature_schema_version=DIRECTIONAL_FEATURE_SCHEMA_V2,
            observed_at=ts,
            actual_tte_seconds=60,
            payload={
                "valuation_pricing": {
                    "up_all_in_cost": 0.50,
                    "down_all_in_cost": 0.52,
                    "implied_p_up_mid": 0.50,
                }
            },
        )
        resolved = ts + timedelta(seconds=65)
        repo.attach_verified_outcome_to_condition_once(
            condition_id=cond_id,
            outcome={
                "settlement_source_kind": "OFFICIAL",
                "outcome_up": (idx % 2 == 0),
                "official_resolved_at": resolved.isoformat(),
            },
            official_resolved_at=resolved,
            attached_at=resolved + timedelta(seconds=1),
        )


# ---------------------------------------------------------------------------
# F08: Artifact checkpoint window + tolerance + decision policy enforced at runtime
# ---------------------------------------------------------------------------


def test_f08_artifact_checkpoint_window_blocks_270s_and_allows_60s_in_daemon(
    tmp_path: Path,
) -> None:
    art_dir = tmp_path / "artifacts"
    art_dir.mkdir()
    art_path, art_payload = _write_v2_artifact(
        art_dir,
        asset=Asset.BTC,
        selected_checkpoint=60,
        checkpoint_tolerance_seconds=12.0,
        min_net_edge=0.05,
        uncertainty_buffer=0.02,
    )
    loaded = load_verified_5m_artifact(art_path)
    assert loaded.selected_checkpoint == 60
    assert loaded.checkpoint_tolerance_seconds == 12.0
    assert loaded.is_within_checkpoint_window(time_remaining_seconds=60.0) is True
    assert loaded.is_within_checkpoint_window(time_remaining_seconds=270.0) is False

    promo_store = art_dir / "promotions.json"
    save_promotion_record(
        promo_store,
        ModelPromotionRecord(
            promotion_id="promo-f08-btc",
            asset=Asset.BTC,
            horizon=Horizon.FIVE_MINUTES,
            model_id=str(art_payload["model_id"]),
            artifact_checksum=str(art_payload["artifact_checksum"]),
            artifact_path=str(art_path),
            state=ModelGovernanceState.LIMITED_PAPER,
            execution_permission=ModelExecutionPermission.LIMITED_PAPER,
            promoted_at=TRAINED_THROUGH + timedelta(hours=1),
            promoted_by="quant-op",
            go_verdict="GO",
            reason="GO_VERIFIED",
        ),
    )

    def _run_at(observed_at: datetime, subdir: str) -> tuple[SQLitePaperRepository, int]:
        work = tmp_path / subdir
        work.mkdir()
        paper = SQLitePaperRepository(work / "paper.sqlite3")
        shadow = SQLiteShadowRepository(work / "shadow.sqlite3")
        paper.initialize()
        shadow.initialize()
        market = Market(
            market_id="m-btc-5m-f08",
            condition_id="cond-btc-5m-f08",
            asset=Asset.BTC,
            horizon=Horizon.FIVE_MINUTES,
            window_start=WINDOW_START,
            window_end=WINDOW_END,
            tokens=(
                MarketToken("tok-up", OutcomeSide.UP),
                MarketToken("tok-down", OutcomeSide.DOWN),
            ),
            settlement_source="https://data.chain.link/streams/btc-usd",
        )
        lin = EventLineage(DataSource.POLYMARKET_CLOB, observed_at, observed_at, observed_at, 1)
        discovery = MarketDiscovery(
            event_id="ev-1",
            slug="btc-5m",
            question="BTC up?",
            market=market,
            settlement=SettlementMetadata(
                market.market_id,
                market.condition_id,
                market.settlement_source,
                "Chainlink 60s TWAP",
                SettlementMethod.CHAINLINK_TWAP,
                "cfg-1",
                Asset.BTC,
                Horizon.FIVE_MINUTES,
                60,
                "v1",
                EventLineage(DataSource.POLYMARKET_GAMMA, observed_at, observed_at, observed_at, 1),
            ),
        )
        ptb = PriceToBeatRecord(
            market.condition_id,
            OfficialReference(
                "ref-ptb",
                market.market_id,
                Asset.BTC,
                Decimal("90000"),
                market.settlement_source,
                WINDOW_START,
                WINDOW_START,
                WINDOW_START,
                True,
            ),
            WINDOW_START,
            "ptb-1",
        )
        features = FeatureVector(
            market.market_id,
            Asset.BTC,
            Horizon.FIVE_MINUTES,
            DIRECTIONAL_FEATURE_SCHEMA_V2,
            (
                FeatureValue("ptb_normalized_distance", Decimal("0.004"), "EXT", observed_at),
                FeatureValue("signal_stability", Decimal("0.95"), "EXT", observed_at),
                FeatureValue("flip_rate", Decimal("0.05"), "EXT", observed_at),
            ),
            observed_at,
        )
        up_book = PolymarketBook(
            market.condition_id,
            "tok-up",
            (PolymarketLevel(Decimal("0.48"), Decimal("50")),),
            (PolymarketLevel(Decimal("0.50"), Decimal("50")),),
            "chk-up",
            Decimal("1"),
            Decimal("0.01"),
            lin,
        )
        down_book = PolymarketBook(
            market.condition_id,
            "tok-down",
            (PolymarketLevel(Decimal("0.48"), Decimal("50")),),
            (PolymarketLevel(Decimal("0.50"), Decimal("50")),),
            "chk-dn",
            Decimal("1"),
            Decimal("0.01"),
            lin,
        )
        fee = FeeSchedule(
            market.condition_id,
            Decimal("0"),
            Decimal("1000"),
            Decimal("0.072"),
            Decimal("1"),
            EventLineage(DataSource.POLYMARKET_CLOB, None, observed_at, observed_at, 2),
            taker_fee_mode="dynamic",
        )
        proxy = ProxyReference(
            "px-1",
            market.market_id,
            Asset.BTC,
            Decimal("90360"),
            "BINANCE",
            observed_at,
            observed_at,
            observed_at,
        )

        class _Client:
            async def collect_bucket(
                self, bucket: MarketBucket, *, now: datetime
            ) -> ShadowMarketState:
                del now
                if bucket == MarketBucket(Asset.BTC, Horizon.FIVE_MINUTES):
                    return ShadowMarketState(
                        bucket=bucket,
                        discovery=discovery,
                        up_book=up_book,
                        down_book=down_book,
                        fee_schedule=fee,
                        up_fee_schedule=fee,
                        down_fee_schedule=fee,
                        proxy_reference=proxy,
                        official_reference=ptb.reference,
                        observed_at=observed_at,
                        price_to_beat=ptb,
                        directional_features=features,
                        ptb_status="PTB_READY",
                        ptb_reason="PTB_ESTABLISHED",
                        feature_status="FEATURES_READY",
                    )
                return ShadowMarketState(
                    bucket=bucket,
                    discovery=None,
                    up_book=None,
                    down_book=None,
                    fee_schedule=None,
                    proxy_reference=None,
                    official_reference=None,
                    observed_at=observed_at,
                    unavailable_reason="NOT_TESTED",
                )

        window = new_evidence_window(
            aws_user_id="u",
            aws_account="a",
            aws_arn="arn:aws:iam::123456789012:user/test",
            started_at=observed_at,
            commit="deadbeef",
        )
        shadow.save_window_once(
            window_id=window.window_id, payload=window.as_dict(), started_at=observed_at
        )
        clock: Any = _StaticClock(observed_at)
        daemon = ShadowDaemon(
            data_client=_Client(),
            paper_repository=paper,
            shadow_repository=shadow,
            evidence_window=window,
            report_dir=work,
            model_artifact_dir=art_dir,
            promotion_store_path=promo_store,
            clock=clock,
        )
        res = asyncio.run(daemon.run_once())
        return paper, res.paper_trades

    # 1. At 270s remaining (30s after window start) -> MUST ABSTAIN with CHECKPOINT_WINDOW_MISMATCH
    paper_early, trades_early = _run_at(WINDOW_START + timedelta(seconds=30), "run_270s")
    assert trades_early == 0
    abstains_early = paper_early.abstains(strategy="DIRECTIONAL_EDGE", asset="BTC", horizon="5m")
    assert any(a.reason == "CHECKPOINT_WINDOW_MISMATCH" for a in abstains_early)

    # 2. At 60s remaining (within 60s +/- 12s) -> executes and persists F03 attribution metadata
    paper_cp, trades_cp = _run_at(WINDOW_END - timedelta(seconds=60), "run_60s")
    assert trades_cp == 1
    trades = paper_cp.trades(strategy="DIRECTIONAL_EDGE", asset="BTC", horizon="5m")
    assert len(trades) == 1
    payload = trades[0].payload
    assert payload["model_artifact_checksum"] == art_payload["artifact_checksum"]
    assert payload["promotion_id"] == "promo-f08-btc"
    assert payload["selected_checkpoint"] == 60
    assert payload["checkpoint_tolerance_seconds"] == 12.0
    assert isinstance(payload["decision_policy"], dict)
    assert payload["decision_policy"]["min_net_edge"] == "0.05"
    assert payload["decision_policy"]["uncertainty_buffer"] == "0.02"


def test_f08_strategy_honors_artifact_decision_policy_thresholds() -> None:
    obs = WINDOW_END - timedelta(seconds=60)
    market = Market(
        market_id="m1",
        condition_id="c1",
        asset=Asset.BTC,
        horizon=Horizon.FIVE_MINUTES,
        window_start=WINDOW_START,
        window_end=WINDOW_END,
        tokens=(MarketToken("up", OutcomeSide.UP), MarketToken("dn", OutcomeSide.DOWN)),
        settlement_source="https://data.chain.link/streams/btc-usd",
    )
    ptb = PriceToBeatRecord(
        "c1",
        OfficialReference(
            "r1",
            "m1",
            Asset.BTC,
            Decimal("90000"),
            market.settlement_source,
            WINDOW_START,
            WINDOW_START,
            WINDOW_START,
            True,
        ),
        WINDOW_START,
        "ptb-1",
    )
    features = FeatureVector(
        "m1",
        Asset.BTC,
        Horizon.FIVE_MINUTES,
        DIRECTIONAL_FEATURE_SCHEMA_V2,
        (
            FeatureValue("signal_stability", Decimal("0.9"), "EXT", obs),
            FeatureValue("flip_rate", Decimal("0.05"), "EXT", obs),
        ),
        obs,
    )
    forecast = ProbabilityForecast(
        "m1",
        Asset.BTC,
        Horizon.FIVE_MINUTES,
        Decimal("0.60"),
        Decimal("0.40"),
        "m",
        "c",
        DIRECTIONAL_FEATURE_SCHEMA_V2,
        obs,
        obs,
    )
    cal = CalibrationReadiness(
        asset=Asset.BTC,
        horizon=Horizon.FIVE_MINUTES,
        calibration_version="c",
        sample_count=100,
        ready=True,
    )
    lin = EventLineage(DataSource.POLYMARKET_CLOB, obs, obs, obs, 1)
    up_book = PolymarketBook(
        "c1",
        "up",
        (),
        (PolymarketLevel(Decimal("0.52"), Decimal("20")),),
        "x",
        Decimal("1"),
        Decimal("0.01"),
        lin,
    )
    fee = FeeSchedule(
        "c1",
        Decimal("0"),
        Decimal("0"),
        None,
        None,
        EventLineage(DataSource.POLYMARKET_CLOB, None, obs, obs, 1),
        taker_fee_mode="bps",
    )
    up_sim = simulate_depth(
        up_book,
        fee,
        side=OrderSide.BUY,
        requested_quantity=Decimal("5"),
        limit_price=Decimal("0.99"),
        role=LiquidityRole.TAKER,
        observed_at=obs,
        policy=PricingPolicy(
            timedelta(seconds=30), timedelta(seconds=30), Decimal("0"), Decimal("0")
        ),
    )
    # Edge = 0.60 - 0.52 - 0.02 = 0.06. With artifact min_net_edge=0.08 -> ABSTAIN!
    strict_policy = DirectionalPolicy(
        minimum_net_edge=Decimal("0.08"),
        uncertainty_buffer=Decimal("0.02"),
        minimum_signal_stability=Decimal("0.70"),
        maximum_flip_rate=Decimal("0.20"),
        max_forecast_age=timedelta(seconds=5),
        target_checkpoint_seconds=Decimal("60"),
        checkpoint_tolerance_seconds=Decimal("12"),
    )
    res = assess_directional_edge(
        market, ptb, features, forecast, cal, up_sim, None, observed_at=obs, policy=strict_policy
    )
    assert res.action is DecisionAction.ABSTAIN
    assert res.reason == "NET_EDGE_BELOW_MINIMUM"


# ---------------------------------------------------------------------------
# F03: Burn-in attribution excludes legacy / other-model / pre-freeze trades
# ---------------------------------------------------------------------------


def test_f03_burn_in_excludes_legacy_other_model_and_pre_freeze_without_deleting(
    tmp_path: Path,
) -> None:
    data_dir = tmp_path / "data"
    art_dir = tmp_path / "artifacts"
    data_dir.mkdir()
    art_dir.mkdir()

    corpus = SQLiteDirectionalCorpusRepository(data_dir / "directional_corpus.sqlite3")
    paper = SQLitePaperRepository(data_dir / "paper.sqlite3")
    corpus.initialize()
    paper.initialize()
    _seed_v2_corpus(corpus, asset=Asset.BTC, count=35)

    art_path, art_payload = _write_v2_artifact(art_dir, asset=Asset.BTC)
    promo_store = art_dir / "promotions.json"
    promoted_at = TRAINED_THROUGH + timedelta(days=1)
    save_promotion_record(
        promo_store,
        ModelPromotionRecord(
            promotion_id="promo-new-btc",
            asset=Asset.BTC,
            horizon=Horizon.FIVE_MINUTES,
            model_id=str(art_payload["model_id"]),
            artifact_checksum=str(art_payload["artifact_checksum"]),
            artifact_path=str(art_path),
            state=ModelGovernanceState.LIMITED_PAPER,
            execution_permission=ModelExecutionPermission.LIMITED_PAPER,
            promoted_at=promoted_at,
            promoted_by="quant-op",
            go_verdict="GO",
            reason="GO_VERIFIED",
        ),
    )

    # Seed 25 winning trades from OLD/unattributed/pre-freeze models that must ALL be excluded:
    post_ts = promoted_at + timedelta(hours=2)
    base_win: dict[str, object] = {
        "side": "UP",
        "p_up": "0.85",
        "realized_paper_pnl": "2.0",
        "win_loss": "WIN",
        "stake": "1.0",
    }
    valid_tol = str(art_payload.get("checkpoint_tolerance_seconds", 12.0))
    valid_policy = {
        "min_net_edge": "0.05",
        "uncertainty_buffer": "0.02",
        "target_checkpoint_seconds": "60",
        "checkpoint_tolerance_seconds": valid_tol,
    }
    valid_model_id = str(art_payload["model_id"])
    bad_cases: list[tuple[str, datetime, dict[str, object]]] = [
        ("legacy-no-checksum", post_ts, dict(base_win)),
        (
            "other-checksum",
            post_ts,
            {
                **base_win,
                "model_version": valid_model_id,
                "model_artifact_checksum": "0" * 64,
                "promotion_id": "promo-new-btc",
                "decision_policy": valid_policy,
            },
        ),
        (
            "other-promo",
            post_ts,
            {
                **base_win,
                "model_version": valid_model_id,
                "model_artifact_checksum": art_payload["artifact_checksum"],
                "promotion_id": "promo-old",
                "decision_policy": valid_policy,
            },
        ),
        (
            "other-policy",
            post_ts,
            {
                **base_win,
                "model_version": valid_model_id,
                "model_artifact_checksum": art_payload["artifact_checksum"],
                "promotion_id": "promo-new-btc",
                "decision_policy": {
                    "min_net_edge": "0.01",
                    "uncertainty_buffer": "0.02",
                    "target_checkpoint_seconds": "60",
                    "checkpoint_tolerance_seconds": valid_tol,
                },
            },
        ),
        (
            "pre-promotion",
            promoted_at - timedelta(minutes=5),
            {
                **base_win,
                "model_version": valid_model_id,
                "model_artifact_checksum": art_payload["artifact_checksum"],
                "promotion_id": "promo-new-btc",
                "decision_policy": valid_policy,
            },
        ),
    ]
    for idx in range(25):
        tag, ts, base_payload = bad_cases[idx % len(bad_cases)]
        obs_ts = ts + timedelta(seconds=idx)
        row_payload = {
            **base_payload,
            "decision_at": obs_ts.isoformat(),
            "window_end": (obs_ts + timedelta(seconds=60)).isoformat(),
        }
        paper.save_trade_snapshot(
            trade_id=f"tr-bad-{tag}-{idx}",
            decision_id=f"dec-bad-{idx}",
            strategy="DIRECTIONAL_EDGE",
            asset="BTC",
            horizon="5m",
            condition_id=f"cond-bad-{idx}",
            side="UP",
            status="SETTLED",
            observed_at=obs_ts,
            payload=row_payload,
        )

    report = run_5m_burn_in_audit(
        data_dir=data_dir,
        artifact_dir=art_dir,
        promotion_store_path=promo_store,
        policy=FiveMinBurnInPolicy(minimum_labeled_conditions=30, minimum_burn_in_trades=20),
        now=WINDOW_START,
    )
    btc = report.assets["BTC"]
    # Zero unattributed trades may enter positive burn-in evidence!
    assert btc.settled_trade_count == 0
    assert btc.excluded_trade_count == 25
    assert btc.excluded_trade_reasons == {
        "ARTIFACT_CHECKSUM_MISMATCH": 5,
        "BEFORE_MODEL_FREEZE_OR_PROMOTION": 5,
        "DECISION_POLICY_MISMATCH": 5,
        "MISSING_ARTIFACT_CHECKSUM": 5,
        "PROMOTION_ID_MISMATCH": 5,
    }
    assert btc.verdict == "INSUFFICIENT_EVIDENCE"
    # Existing rows were NOT deleted (read-only audit)!
    assert len(paper.trades(strategy="DIRECTIONAL_EDGE", asset="BTC", horizon="5m")) == 25


# ---------------------------------------------------------------------------
# F04: Missing CLOB benchmark or missing probabilities -> INSUFFICIENT_EVIDENCE
# ---------------------------------------------------------------------------


def test_f04_missing_clob_benchmark_or_missing_probabilities_never_pass_or_go(
    tmp_path: Path,
) -> None:
    for case in ("missing_clob", "missing_probabilities"):
        work = tmp_path / case
        data_dir = work / "data"
        art_dir = work / "artifacts"
        data_dir.mkdir(parents=True)
        art_dir.mkdir(parents=True)

        corpus = SQLiteDirectionalCorpusRepository(data_dir / "directional_corpus.sqlite3")
        paper = SQLitePaperRepository(data_dir / "paper.sqlite3")
        corpus.initialize()
        paper.initialize()
        _seed_v2_corpus(corpus, asset=Asset.BTC, count=35)

        art_path, art_payload = _write_v2_artifact(
            art_dir,
            asset=Asset.BTC,
            include_clob_benchmark=(case != "missing_clob"),
        )
        promo_store = art_dir / "promotions.json"
        save_promotion_record(
            promo_store,
            ModelPromotionRecord(
                promotion_id="promo-f04",
                asset=Asset.BTC,
                horizon=Horizon.FIVE_MINUTES,
                model_id=str(art_payload["model_id"]),
                artifact_checksum=str(art_payload["artifact_checksum"]),
                artifact_path=str(art_path),
                state=ModelGovernanceState.LIMITED_PAPER,
                execution_permission=ModelExecutionPermission.LIMITED_PAPER,
                promoted_at=TRAINED_THROUGH,
                promoted_by="quant-op",
                go_verdict="GO",
                reason="GO_VERIFIED",
            ),
        )
        for idx in range(24):
            obs_ts = TRAINED_THROUGH + timedelta(days=2, minutes=5 * idx)
            payload: dict[str, object] = {
                "side": "UP",
                "stake": "1.00",
                "cost_basis_usdc": "1.00",
                "realized_paper_pnl": "0.80",
                "win_loss": "WIN",
                "model_version": art_payload["model_id"],
                "model_artifact_checksum": art_payload["artifact_checksum"],
                "promotion_id": "promo-f04",
                "selected_checkpoint": 60,
                "checkpoint_tolerance_seconds": 12.0,
                "decision_at": obs_ts.isoformat(),
                "window_end": (obs_ts + timedelta(seconds=60)).isoformat(),
                "decision_policy": {
                    "min_net_edge": "0.05",
                    "uncertainty_buffer": "0.02",
                    "target_checkpoint_seconds": "60",
                    "checkpoint_tolerance_seconds": "12.0",
                },
                "real_order_submission": False,
            }
            if case != "missing_probabilities":
                payload["p_up"] = "0.82"
            paper.save_trade_snapshot(
                trade_id=f"tr-f04-{idx}",
                decision_id=f"dec-f04-{idx}",
                strategy="DIRECTIONAL_EDGE",
                asset="BTC",
                horizon="5m",
                condition_id=f"cond-f04-{idx}",
                side="UP",
                status="SETTLED",
                observed_at=obs_ts,
                payload=payload,
            )

        report = run_5m_burn_in_audit(
            data_dir=data_dir,
            artifact_dir=art_dir,
            promotion_store_path=promo_store,
            policy=FiveMinBurnInPolicy(minimum_labeled_conditions=30, minimum_burn_in_trades=20),
            now=WINDOW_START,
        )
        btc = report.assets["BTC"]
        assert btc.verdict == "INSUFFICIENT_EVIDENCE"
        assert btc.verdict != "GO_PAPER_CANDIDATE"
        if case == "missing_clob":
            assert "V2_ARTIFACT_CLOB_BENCHMARK_MISSING" in btc.failed_gates
            art_gate = next(
                g for g in btc.gate_table if g["gate"] == "Verified V2 Artifact & CLOB Skill"
            )
            assert art_gate["result"] == "INSUFFICIENT_EVIDENCE"
        else:
            assert "BURN_IN_PROBABILITY_EVIDENCE_MISSING" in btc.failed_gates
            brier_gate = next(
                g for g in btc.gate_table if g["gate"] == "Burn-In Calibration (Brier)"
            )
            assert brier_gate["result"] == "INSUFFICIENT_EVIDENCE"
        # Report generation is strictly read-only and never enables real orders
        assert report.as_dict()["real_order_submission"] is False
