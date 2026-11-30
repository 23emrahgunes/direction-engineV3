"""Stage 4 unit & integration tests: two-sided underdog decision, Fractional Kelly, real risk."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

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
    StrategyCandidate,
    StrategyKind,
)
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
    save_promotion_record,
)
from direction_engine_v3.pricing import LiquidityRole, PricingPolicy, simulate_depth
from direction_engine_v3.risk import (
    KellySizingPolicy,
    OpenExposure,
    PortfolioState,
    size_binary_fractional_kelly,
)
from direction_engine_v3.shadow.daemon import (
    ShadowDaemon,
    ShadowMarketState,
    _risk_decision,
    new_evidence_window,
)
from direction_engine_v3.shadow.storage import SQLiteShadowRepository
from direction_engine_v3.storage import SQLitePaperRepository
from direction_engine_v3.strategies.directional import (
    DirectionalPolicy,
    assess_directional_edge,
    build_directional_decision_audit,
)

NOW = datetime(2026, 7, 1, 12, 3, 0, tzinfo=UTC)
WINDOW_START = datetime(2026, 7, 1, 12, 0, 0, tzinfo=UTC)
WINDOW_END = datetime(2026, 7, 1, 12, 5, 0, tzinfo=UTC)
TRAINED_THROUGH = datetime(2026, 7, 1, 11, 0, 0, tzinfo=UTC)
POLICY = DirectionalPolicy(
    minimum_net_edge=Decimal("0.03"),
    uncertainty_buffer=Decimal("0.01"),
    minimum_signal_stability=Decimal("0.70"),
    maximum_flip_rate=Decimal("0.20"),
    max_forecast_age=timedelta(seconds=5),
)


def _market() -> Market:
    return Market(
        market_id="btc-5m-mkt-1",
        condition_id="cond-btc-5m-1",
        asset=Asset.BTC,
        horizon=Horizon.FIVE_MINUTES,
        tokens=(
            MarketToken("up-tok", OutcomeSide.UP),
            MarketToken("down-tok", OutcomeSide.DOWN),
        ),
        window_start=WINDOW_START,
        window_end=WINDOW_END,
        settlement_source="chainlink-btc-usd",
    )


def _ptb(market: Market) -> PriceToBeatRecord:
    ref = OfficialReference(
        "ref-ptb-1",
        market.market_id,
        market.asset,
        Decimal("65000"),
        "chainlink-btc-usd",
        WINDOW_START,
        WINDOW_START,
        WINDOW_START,
        True,
    )
    return PriceToBeatRecord(market.condition_id, ref, WINDOW_START, "ptb-1")


def _features(market: Market, *, generated_at: datetime = NOW) -> FeatureVector:
    return FeatureVector(
        market_id=market.market_id,
        asset=market.asset,
        horizon=market.horizon,
        feature_set_version=DIRECTIONAL_FEATURE_SCHEMA_V2,
        features=(
            FeatureValue("ptb_normalized_distance", Decimal("0.001"), "EXT", generated_at),
            FeatureValue("signal_stability", Decimal("0.90"), "EXT", generated_at),
            FeatureValue("flip_rate", Decimal("0.10"), "EXT", generated_at),
        ),
        generated_at=generated_at,
    )


def _book(
    token_id: str,
    *,
    bid: str,
    ask: str,
    qty: str = "20",
    book_ts: datetime = NOW,
) -> PolymarketBook:
    lineage = EventLineage(DataSource.POLYMARKET_CLOB, book_ts, book_ts, book_ts, 1)
    return PolymarketBook(
        "cond-btc-5m-1",
        token_id,
        (PolymarketLevel(Decimal(bid), Decimal(qty)),),
        (PolymarketLevel(Decimal(ask), Decimal(qty)),),
        f"{token_id}-hash",
        Decimal("5"),
        Decimal("0.01"),
        lineage,
    )


def _fee(*, bps: str = "0") -> FeeSchedule:
    lineage = EventLineage(DataSource.POLYMARKET_CLOB, None, NOW, NOW, 1)
    return FeeSchedule(
        "cond-btc-5m-1",
        Decimal("0"),
        Decimal(bps),
        Decimal("0.07"),
        Decimal("1"),
        lineage,
    )


def _sim(book: PolymarketBook, *, fee_bps: str = "0", qty: str = "5"):
    return simulate_depth(
        book,
        _fee(bps=fee_bps),
        side=OrderSide.BUY,
        requested_quantity=Decimal(qty),
        limit_price=Decimal("1"),
        role=LiquidityRole.TAKER,
        observed_at=NOW,
        policy=PricingPolicy(
            max_book_age=timedelta(seconds=30),
            max_fee_age=timedelta(seconds=30),
            slippage_buffer_bps=Decimal("0"),
            fee_buffer_bps=Decimal("0"),
        ),
    )


def _forecast(market: Market, *, p_up: str) -> ProbabilityForecast:
    p = Decimal(p_up)
    return ProbabilityForecast(
        market_id=market.market_id,
        asset=market.asset,
        horizon=market.horizon,
        p_up=p,
        p_down=Decimal("1") - p,
        model_version="FIVE_MIN_BTC_60S_L2_LOGISTIC",
        calibration_version="PLATT:abcdef123456",
        feature_set_version=DIRECTIONAL_FEATURE_SCHEMA_V2,
        feature_as_of=NOW,
        generated_at=NOW,
    )


def _cal() -> CalibrationReadiness:
    return CalibrationReadiness(Asset.BTC, Horizon.FIVE_MINUTES, "PLATT:abcdef123456", 120, True)


def test_assess_directional_edge_picks_positive_ev_underdog_and_audits_both_sides() -> None:
    mkt = _market()
    up_sim = _sim(_book("up-tok", bid="0.70", ask="0.72"))
    down_sim = _sim(_book("down-tok", bid="0.23", ask="0.25"))
    fc = _forecast(mkt, p_up="0.60")
    feats = _features(mkt)
    ptb = _ptb(mkt)

    assessment = assess_directional_edge(
        mkt,
        ptb,
        feats,
        fc,
        _cal(),
        up_sim,
        down_sim,
        observed_at=NOW,
        policy=POLICY,
    )
    assert assessment.action is DecisionAction.TRADE
    assert assessment.reason == "PRE_RISK_CANDIDATE"
    # Model says UP is 60%, DOWN is 40% — DOWN at 0.25 has +0.14 net edge (underdog!)
    assert assessment.selected_side is OutcomeSide.DOWN
    assert assessment.selected_probability == Decimal("0.40")
    assert down_sim.all_in_cost_per_share is not None
    assert up_sim.all_in_cost_per_share is not None
    assert assessment.executable_cost == down_sim.all_in_cost_per_share
    assert (
        assessment.net_edge
        == Decimal("0.40") - down_sim.all_in_cost_per_share - POLICY.uncertainty_buffer
    )
    assert assessment.net_edge > Decimal("0.10")
    assert assessment.candidate is not None
    assert assessment.candidate.outcome_side is OutcomeSide.DOWN

    audit = build_directional_decision_audit(
        mkt,
        ptb,
        feats,
        fc,
        _cal(),
        up_sim,
        down_sim,
        observed_at=NOW,
        policy=POLICY,
        assessment=assessment,
    )
    pricing_audit = audit["pricing"]
    assert isinstance(pricing_audit, dict)
    assert pricing_audit["underdog_selected"] is True
    assert Decimal(str(pricing_audit["up_net_edge"])) < Decimal("0")
    assert Decimal(str(pricing_audit["down_net_edge"])) == assessment.net_edge


def test_assess_directional_edge_asymmetric_50_50_trades_while_symmetric_tie_abstains() -> None:
    mkt = _market()
    fc_50 = _forecast(mkt, p_up="0.50")

    # Asymmetric pricing at p=0.50 -> UP at 0.35 (+fee) has strong positive edge -> TRADE UP
    up_sim = _sim(_book("up-tok", bid="0.33", ask="0.35"))
    down_sim = _sim(_book("down-tok", bid="0.63", ask="0.65"))
    asym = assess_directional_edge(
        mkt,
        _ptb(mkt),
        _features(mkt),
        fc_50,
        _cal(),
        up_sim,
        down_sim,
        observed_at=NOW,
        policy=POLICY,
    )
    assert asym.action is DecisionAction.TRADE
    assert asym.selected_side is OutcomeSide.UP
    assert up_sim.all_in_cost_per_share is not None
    assert (
        asym.net_edge
        == Decimal("0.50") - up_sim.all_in_cost_per_share - POLICY.uncertainty_buffer
    )
    assert asym.net_edge > Decimal("0.10")

    # Symmetric pricing at p=0.50 -> exact tie -> NO_DIRECTIONAL_SIDE
    sym = assess_directional_edge(
        mkt,
        _ptb(mkt),
        _features(mkt),
        fc_50,
        _cal(),
        _sim(_book("up-tok", bid="0.50", ask="0.52")),
        _sim(_book("down-tok", bid="0.50", ask="0.52")),
        observed_at=NOW,
        policy=POLICY,
    )
    assert sym.action is DecisionAction.ABSTAIN
    assert sym.reason == "NO_DIRECTIONAL_SIDE"

    # One side unfillable (None) while underdog DOWN is executable with +0.14 edge -> TRADE DOWN
    one_side = assess_directional_edge(
        mkt,
        _ptb(mkt),
        _features(mkt),
        _forecast(mkt, p_up="0.60"),
        _cal(),
        None,
        _sim(_book("down-tok", bid="0.23", ask="0.25")),
        observed_at=NOW,
        policy=POLICY,
    )
    assert one_side.action is DecisionAction.TRADE
    assert one_side.selected_side is OutcomeSide.DOWN


def test_fractional_kelly_binary_sizing_formula_caps_and_rejections() -> None:
    policy = KellySizingPolicy(
        kelly_fraction=Decimal("0.25"),
        max_equity_fraction_per_trade=Decimal("0.05"),
        max_stake_usdc=Decimal("5.00"),
        min_stake_usdc=Decimal("0.25"),
    )

    # Underdog: p=0.40, u=0.01, c=0.25 -> f* = 0.14/0.75 = 0.186667, qK = 0.046667, stake = 1.8667
    underdog = size_binary_fractional_kelly(
        selected_probability=Decimal("0.40"),
        uncertainty_buffer=Decimal("0.01"),
        all_in_cost_per_share=Decimal("0.25"),
        current_equity_usdc=Decimal("40.00"),
        max_affordable_capital=Decimal("5.00"),
        policy=policy,
    )
    assert underdog.approved is True
    assert float(underdog.full_kelly_fraction) == pytest.approx(0.14 / 0.75, abs=1e-5)
    assert float(underdog.applied_kelly_fraction) == pytest.approx(0.25 * 0.14 / 0.75, abs=1e-5)
    assert underdog.target_stake_usdc == Decimal("1.8667")
    assert float(underdog.target_shares) == pytest.approx(1.8667 / 0.25, abs=1e-4)

    # 5% equity cap binds on high-conviction favorite: p=0.95, u=0.01, c=0.60 -> capped at $2.00
    capped_eq = size_binary_fractional_kelly(
        selected_probability=Decimal("0.95"),
        uncertainty_buffer=Decimal("0.01"),
        all_in_cost_per_share=Decimal("0.60"),
        current_equity_usdc=Decimal("40.00"),
        max_affordable_capital=Decimal("10.00"),
        policy=policy,
    )
    assert capped_eq.approved is True
    assert capped_eq.applied_kelly_fraction == Decimal("0.050000")
    assert capped_eq.target_stake_usdc == Decimal("2.0000")

    # Hard USDC cap ($5.00) binds on large bankroll ($500 * 5% = $25 -> capped to $5.00)
    capped_usdc = size_binary_fractional_kelly(
        selected_probability=Decimal("0.90"),
        uncertainty_buffer=Decimal("0.01"),
        all_in_cost_per_share=Decimal("0.60"),
        current_equity_usdc=Decimal("500.00"),
        max_affordable_capital=Decimal("100.00"),
        policy=policy,
    )
    assert capped_usdc.approved is True
    assert capped_usdc.target_stake_usdc == Decimal("5.0000")

    # Non-positive edge rejected
    no_edge = size_binary_fractional_kelly(
        selected_probability=Decimal("0.51"),
        uncertainty_buffer=Decimal("0.01"),
        all_in_cost_per_share=Decimal("0.50"),
        current_equity_usdc=Decimal("40.00"),
        max_affordable_capital=Decimal("5.00"),
        policy=policy,
    )
    assert no_edge.approved is False
    assert no_edge.reason == "NON_POSITIVE_KELLY_EDGE"

    # Below min_stake_usdc rejected
    tiny = size_binary_fractional_kelly(
        selected_probability=Decimal("0.40"),
        uncertainty_buffer=Decimal("0.01"),
        all_in_cost_per_share=Decimal("0.37"),
        current_equity_usdc=Decimal("20.00"),
        max_affordable_capital=Decimal("5.00"),
        policy=policy,
    )
    assert tiny.approved is False
    assert tiny.reason == "KELLY_STAKE_BELOW_MINIMUM"

    # Below minimum_order_shares rejected without inflating stake above Kelly
    below_min_shares = size_binary_fractional_kelly(
        selected_probability=Decimal("0.70"),
        uncertainty_buffer=Decimal("0.01"),
        all_in_cost_per_share=Decimal("0.60"),
        current_equity_usdc=Decimal("40.00"),
        max_affordable_capital=Decimal("5.00"),
        policy=policy,
        minimum_order_shares=Decimal("5"),
    )
    assert below_min_shares.approved is False
    assert below_min_shares.reason == "KELLY_STAKE_BELOW_MIN_ORDER_SIZE"


def test_risk_decision_inspects_selected_down_book_and_enforces_real_limits() -> None:
    mkt = _market()
    bucket = MarketBucket(Asset.BTC, Horizon.FIVE_MINUTES)
    down_candidate = StrategyCandidate(
        candidate_id="cand-down-1",
        strategy=StrategyKind.DIRECTIONAL_EDGE,
        market_id=mkt.market_id,
        required_capital=Decimal("1.25"),
        expected_net_value=Decimal("0.70"),
        quality_score=Decimal("0.40"),
        created_at=NOW,
        expires_at=NOW + timedelta(seconds=5),
        outcome_side=OutcomeSide.DOWN,
    )

    # 1. Wide DOWN spread (0.12 > 0.08) with tight UP spread (0.01) MUST be rejected!
    state_wide_down = ShadowMarketState(
        bucket=bucket,
        discovery=None,
        up_book=_book("up-tok", bid="0.71", ask="0.72"),
        down_book=_book("down-tok", bid="0.13", ask="0.25"),
        fee_schedule=_fee(),
        proxy_reference=None,
        official_reference=None,
        observed_at=NOW,
    )
    wide_res = _risk_decision(
        down_candidate, mkt, state_wide_down, approved_id="risk-wide"
    )
    assert wide_res.approved is False
    assert "SPREAD_TOO_WIDE" in wide_res.reason_codes

    # 2. High price impact (0.06 > 0.04) rejected
    tight_down_book = _book("down-tok", bid="0.23", ask="0.25")
    state_tight = replace(state_wide_down, down_book=tight_down_book)
    high_impact_sim = replace(
        _sim(tight_down_book),
        depth_impact_per_share=Decimal("0.06"),
    )
    impact_res = _risk_decision(
        down_candidate,
        mkt,
        state_tight,
        approved_id="risk-impact",
        pricing=high_impact_sim,
        required_shares=Decimal("5"),
    )
    assert impact_res.approved is False
    assert "PRICE_IMPACT_TOO_HIGH" in impact_res.reason_codes

    # 3. Stale DOWN book (20s > 15s) rejected
    stale_state = replace(
        state_tight,
        down_book=_book("down-tok", bid="0.23", ask="0.25", book_ts=NOW - timedelta(seconds=20)),
    )
    stale_res = _risk_decision(down_candidate, mkt, stale_state, approved_id="risk-stale")
    assert stale_res.approved is False
    assert "BOOK_STALE_OR_FUTURE" in stale_res.reason_codes

    # 4. Real portfolio limits: daily loss (-4.50 <= -10% of 40), drawdown (6.50 >= 15% of 40),
    #    overlapping same-asset position
    bad_portfolio = PortfolioState(
        bankroll_available=Decimal("30.00"),
        exposures=(
            OpenExposure(
                "pos-1",
                "other-btc-mkt",
                Asset.BTC,
                Horizon.FIVE_MINUTES,
                Decimal("2.00"),
                WINDOW_END,
            ),
        ),
        realized_pnl_today=Decimal("-4.50"),
        drawdown=Decimal("6.50"),
        consecutive_losses=2,
        cooldown_until=None,
        kill_switch_active=False,
        ledger_reconciled=True,
        assessed_at=NOW,
    )
    port_res = _risk_decision(
        down_candidate,
        mkt,
        state_tight,
        portfolio_state=bad_portfolio,
        approved_id="risk-port",
    )
    assert port_res.approved is False
    assert "DAILY_LOSS_LIMIT" in port_res.reason_codes
    assert "DRAWDOWN_LIMIT" in port_res.reason_codes
    assert "OVERLAPPING_ASSET_LIMIT" in port_res.reason_codes

    # 5. Clean DOWN book + clean portfolio -> APPROVED
    clean_sim = _sim(tight_down_book)
    ok_res = _risk_decision(
        down_candidate,
        mkt,
        state_tight,
        approved_id="risk-ok",
        pricing=clean_sim,
        required_shares=Decimal("5"),
    )
    assert ok_res.approved is True


def test_shadow_daemon_executes_promoted_underdog_with_kelly_and_blocks_wide_down_spread(
    tmp_path: Path,
) -> None:
    # Build a GO v2 BTC-5m artifact whose intercept = ln(0.60/0.40) ≈ 0.405465 -> p_up = 0.60
    art_dir = tmp_path / "artifacts"
    art_dir.mkdir()
    payload: dict[str, object] = {
        "artifact_schema_version": FIVE_MIN_ARTIFACT_SCHEMA_VERSION,
        "model_id": "FIVE_MIN_BTC_60S_L2_LOGISTIC",
        "asset": "BTC",
        "horizon": "5m",
        "feature_schema_version": DIRECTIONAL_FEATURE_SCHEMA_V2,
        "selected_checkpoint": 120,
        "selected_regularization": "strong",
        "l2_penalty": 0.3,
        "dataset": {
            "asset": "BTC",
            "horizon": "5m",
            "unique_conditions": 180,
            "latest": TRAINED_THROUGH.isoformat(),
            "checkpoint_counts": {"120": 180},
        },
        "model": {
            "family": "L2_LOGISTIC",
            "feature_names": ["ptb_normalized_distance"],
            "coefficients": [0.0],
            "intercept": 0.4054651081,
            "phi_weight": None,
            "scaler": {"means": [0.0], "scales": [0.002]},
            "platt_calibrator": None,
        },
        "decision_policy": {
            "min_net_edge": 0.03,
            "uncertainty_buffer": 0.01,
            "selection_rule": "argmax_two_sided_net_edge_with_abstain",
        },
        "benchmarks": {},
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
    payload["artifact_checksum"] = compute_v2_artifact_checksum(payload)
    art_path = art_dir / "btc_5m_v2_artifact.json"
    art_path.write_text(json.dumps(payload), encoding="utf-8")

    store_path = art_dir / "promotions.json"
    save_promotion_record(
        store_path,
        ModelPromotionRecord(
            promotion_id="promo-stage4-btc",
            asset=Asset.BTC,
            horizon=Horizon.FIVE_MINUTES,
            model_id=str(payload["model_id"]),
            artifact_checksum=str(payload["artifact_checksum"]),
            artifact_path=str(art_path),
            state=ModelGovernanceState.LIMITED_PAPER,
            execution_permission=ModelExecutionPermission.LIMITED_PAPER,
            promoted_at=TRAINED_THROUGH,
            promoted_by="quant-op",
            go_verdict="GO",
            reason="STAGE4_TEST",
        ),
    )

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

    class _StaticClock:
        def utc_now(self) -> datetime:
            return NOW

        def monotonic_ns(self) -> int:
            return 1

    class _NoopClient:
        async def collect_bucket(self, bucket: MarketBucket, *, now: datetime) -> object:
            raise AssertionError("not called")

    daemon = ShadowDaemon(
        data_client=_NoopClient(),  # type: ignore[arg-type]
        paper_repository=paper,
        shadow_repository=shadow,
        evidence_window=window,
        report_dir=tmp_path,
        clock=_StaticClock(),  # type: ignore[arg-type]
        model_artifact_dir=art_dir,
        promotion_store_path=store_path,
    )

    mkt = _market()
    lineage = EventLineage(DataSource.POLYMARKET_GAMMA, NOW, NOW, NOW, 1)
    discovery = MarketDiscovery(
        "ev-1",
        "btc-updown-5m-1",
        "Will BTC go up?",
        mkt,
        SettlementMetadata(
            mkt.market_id,
            mkt.condition_id,
            mkt.settlement_source,
            "rules",
            SettlementMethod.CHAINLINK_TWAP,
            "btc-5m-twap-60",
            mkt.asset,
            mkt.horizon,
            60,
            "1",
            lineage,
        ),
    )
    bucket = MarketBucket(Asset.BTC, Horizon.FIVE_MINUTES)

    # Case A: Wide down_book spread (0.15 > 0.08) with tight up_book -> Risk rejects!
    wide_down_state = ShadowMarketState(
        bucket=bucket,
        discovery=discovery,
        up_book=_book("up-tok", bid="0.71", ask="0.72"),
        down_book=_book("down-tok", bid="0.10", ask="0.25"),
        fee_schedule=_fee(),
        proxy_reference=None,
        official_reference=None,
        observed_at=NOW,
        price_to_beat=_ptb(mkt),
        directional_features=_features(mkt),
        ptb_status="OFFICIAL_PTB_READY",
        feature_status="FEATURES_READY",
    )
    abstains_wide, traded_wide = daemon._evaluate_directional(
        wide_down_state, cycle_id="cycle-wide"
    )
    assert traded_wide is False
    assert abstains_wide >= 1
    assert any("SPREAD_TOO_WIDE" in item.reason for item in paper.abstains())
    assert paper.trades() == ()

    # Case B: Tight down_book (spread=0.02) -> executes promoted underdog DOWN with Kelly sizing!
    tight_down_state = replace(
        wide_down_state,
        down_book=_book("down-tok", bid="0.23", ask="0.25"),
    )
    _, traded_tight = daemon._evaluate_directional(
        tight_down_state, cycle_id="cycle-tight"
    )
    assert traded_tight is True
    trades = paper.trades()
    assert len(trades) == 1
    trade = trades[0]
    assert trade.side == "DOWN"
    assert trade.payload["underdog_selected"] is True
    assert trade.payload["kelly_approved"] is True
    assert trade.payload["real_order_submission"] is False
    assert Decimal(str(trade.payload["stake"])) <= Decimal("2.00")
    assert Decimal(str(trade.payload["stake"])) >= Decimal("0.25")
