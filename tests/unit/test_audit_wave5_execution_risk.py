"""Audit Wave 5 remediation tests: F05, F06, F07, EXTRA-1, and EXTRA-2.

Covers:
- F05: Real ShadowDaemon entry clock checks (expired candidate, stale book/fee at entry,
  distinct observed_at / decision_at / submitted_at / filled_at persistence).
- F06: Fractional Kelly minimum order shares, size_step quantization, multi-level book
  re-simulation degrading net edge -> ABSTAIN, and expected_net_value calculation without
  double division.
- F07: UTC day-bounded daily realized PnL separate from cumulative PnL and drawdown
  (yesterday's gain cannot mask today's daily loss limit).
- EXTRA-1: Partial fill (fill_fraction < 1) rejected as non-executable in daemon pricing,
  five_minute_trainer, five_minute_burn_in, sol5m_go_no_go, and sol5m_prospective.
- EXTRA-2: Atomic single-transaction persistence of paper_executions + audit_events +
  paper_trade_snapshots (rollback leaves zero orphans) and idempotent additive SQLite
  migration preserving legacy rows.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from direction_engine_v3.domain import (
    Asset,
    ExecutionPlan,
    FeatureValue,
    FeatureVector,
    Horizon,
    Market,
    MarketToken,
    OfficialReference,
    OrderIntent,
    OrderSide,
    OutcomeSide,
    StrategyCandidate,
    StrategyKind,
    TimeInForce,
    TradingMode,
)
from direction_engine_v3.evaluation.five_minute_burn_in import _read_corpus_5m_stats
from direction_engine_v3.evaluation.five_minute_trainer import _extract_two_sided_valuation
from direction_engine_v3.evaluation.sol5m_go_no_go import _extract_executable_cost
from direction_engine_v3.evaluation.sol5m_prospective import run_sol5m_prospective_evaluation
from direction_engine_v3.execution.paper import PaperFillEvidence, PaperGateway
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
    ModelExecutionPermission,
    ModelGovernanceState,
    ModelPromotionRecord,
    compute_v2_artifact_checksum,
    save_promotion_record,
)
from direction_engine_v3.pricing import LiquidityRole, PricingPolicy, simulate_depth
from direction_engine_v3.risk import (
    KellySizingPolicy,
    size_binary_fractional_kelly,
)
from direction_engine_v3.shadow.daemon import (
    ShadowDaemon,
    ShadowMarketState,
    _checkpoint_valuation_pricing,
    _pricing_cost_float,
    _pricing_cost_payload,
    _prospective_side_pricing_reason,
    _risk_decision,
    new_evidence_window,
)
from direction_engine_v3.shadow.storage import SQLiteShadowRepository
from direction_engine_v3.storage import SQLiteDirectionalCorpusRepository, SQLitePaperRepository
from direction_engine_v3.storage.directional_corpus import (
    SOL5M_PROSPECTIVE_EVIDENCE_SCHEMA_VERSION,
)

WINDOW_START = datetime(2026, 7, 1, 12, 0, 0, tzinfo=UTC)
WINDOW_END = datetime(2026, 7, 1, 12, 5, 0, tzinfo=UTC)
# Exactly 60s before WINDOW_END so it matches selected_checkpoint=60
OBS_TIME = datetime(2026, 7, 1, 12, 4, 0, tzinfo=UTC)
TRAINED_THROUGH = datetime(2026, 7, 1, 11, 0, 0, tzinfo=UTC)


class _SteppingClock:
    def __init__(self, times: list[datetime]) -> None:
        self._times = list(times)
        self._index = 0

    def utc_now(self) -> datetime:
        if self._index < len(self._times):
            current = self._times[self._index]
            self._index += 1
            return current
        return self._times[-1]

    def monotonic_ns(self) -> int:
        return (self._index + 1) * 1_000_000


class _NoopClient:
    async def collect_bucket(self, bucket: MarketBucket, *, now: datetime) -> object:
        raise AssertionError("not called")


def _market() -> Market:
    return Market(
        market_id="btc-5m-mkt-w5",
        condition_id="cond-btc-5m-w5",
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
        "ref-ptb-w5",
        market.market_id,
        market.asset,
        Decimal("65000"),
        "chainlink-btc-usd",
        WINDOW_START,
        WINDOW_START,
        WINDOW_START,
        True,
    )
    return PriceToBeatRecord(market.condition_id, ref, WINDOW_START, "ptb-w5")


def _features(market: Market, *, generated_at: datetime = OBS_TIME) -> FeatureVector:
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
    bids: tuple[tuple[str, str], ...],
    asks: tuple[tuple[str, str], ...],
    min_order_size: str = "5",
    book_ts: datetime = OBS_TIME,
) -> PolymarketBook:
    lineage = EventLineage(DataSource.POLYMARKET_CLOB, book_ts, book_ts, book_ts, 1)
    return PolymarketBook(
        "cond-btc-5m-w5",
        token_id,
        tuple(PolymarketLevel(Decimal(p), Decimal(q)) for p, q in bids),
        tuple(PolymarketLevel(Decimal(p), Decimal(q)) for p, q in asks),
        f"{token_id}-hash",
        Decimal(min_order_size),
        Decimal("0.01"),
        lineage,
    )


def _fee(*, bps: str = "0", fee_ts: datetime = OBS_TIME) -> FeeSchedule:
    lineage = EventLineage(DataSource.POLYMARKET_CLOB, fee_ts, fee_ts, fee_ts, 1)
    return FeeSchedule(
        "cond-btc-5m-w5",
        Decimal("0"),
        Decimal(bps),
        Decimal("0.072"),
        Decimal("1"),
        lineage,
    )


def _make_daemon(
    tmp_path: Path,
    *,
    clock: object,
    min_net_edge: float = 0.03,
) -> tuple[ShadowDaemon, SQLitePaperRepository, MarketDiscovery]:
    art_dir = tmp_path / "artifacts"
    art_dir.mkdir(exist_ok=True)
    # Intercept = ln(0.60/0.40) -> p_up = 0.60, p_down = 0.40
    payload: dict[str, object] = {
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
            "latest": TRAINED_THROUGH.isoformat(),
            "checkpoint_counts": {"60": 180},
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
            "min_net_edge": min_net_edge,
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
            promotion_id="promo-w5-btc",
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
            reason="WAVE5_TEST",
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
        started_at=OBS_TIME,
        commit="abcdef1234567890",
    )
    daemon = ShadowDaemon(
        data_client=_NoopClient(),  # type: ignore[arg-type]
        paper_repository=paper,
        shadow_repository=shadow,
        evidence_window=window,
        report_dir=tmp_path,
        clock=clock,  # type: ignore[arg-type]
        model_artifact_dir=art_dir,
        promotion_store_path=store_path,
    )
    mkt = _market()
    lineage = EventLineage(DataSource.POLYMARKET_GAMMA, OBS_TIME, OBS_TIME, OBS_TIME, 1)
    discovery = MarketDiscovery(
        "ev-w5",
        "btc-updown-5m-w5",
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
    return daemon, paper, discovery


def _state(
    discovery: MarketDiscovery,
    *,
    up_book: PolymarketBook | None = None,
    down_book: PolymarketBook | None = None,
    fee: FeeSchedule | None = None,
    observed_at: datetime = OBS_TIME,
) -> ShadowMarketState:
    mkt = discovery.market
    return ShadowMarketState(
        bucket=MarketBucket(Asset.BTC, Horizon.FIVE_MINUTES),
        discovery=discovery,
        up_book=up_book or _book("up-tok", bids=(("0.71", "20"),), asks=(("0.72", "20"),)),
        down_book=down_book or _book("down-tok", bids=(("0.23", "20"),), asks=(("0.25", "20"),)),
        fee_schedule=fee or _fee(),
        proxy_reference=None,
        official_reference=None,
        observed_at=observed_at,
        price_to_beat=_ptb(mkt),
        directional_features=_features(mkt, generated_at=observed_at),
        ptb_status="OFFICIAL_PTB_READY",
        feature_status="FEATURES_READY",
    )


# ---------------------------------------------------------------------------
# F05: Entry clock in real ShadowDaemon execution path
# ---------------------------------------------------------------------------


def test_f05_daemon_rejects_expired_candidate_when_entry_clock_advances(tmp_path: Path) -> None:
    # Candidate is built at OBS_TIME (expires_at = OBS_TIME + 5s), then wall clock is
    # already OBS_TIME + 12s when _execute_directional_paper evaluates entry.
    clock = _SteppingClock([OBS_TIME + timedelta(seconds=12)])
    daemon, paper, discovery = _make_daemon(tmp_path, clock=clock)
    market_state = _state(discovery)

    abstains, traded = daemon._evaluate_directional(market_state, cycle_id="cycle-f05-expired")

    assert traded is False
    assert abstains >= 1
    assert paper.trades() == ()
    assert any(
        "CANDIDATE_EXPIRED_BEFORE_ENTRY" in item.reason for item in paper.abstains()
    )


def test_f05_daemon_rejects_stale_book_at_entry_even_when_state_observed_at_was_fresh(
    tmp_path: Path,
) -> None:
    # Book is 28s old at OBS_TIME (fresh under 30s pricing policy), so candidate is created.
    # By the time _execute_directional_paper checks entry at OBS_TIME + 4s (still before 5s
    # candidate expiry), book age is 32s (> 30s max_book_age) -> must reject!
    clock = _SteppingClock([OBS_TIME + timedelta(seconds=4)])
    daemon, paper, discovery = _make_daemon(tmp_path, clock=clock)
    aging_book_ts = OBS_TIME - timedelta(seconds=28)
    market_state = _state(
        discovery,
        down_book=_book(
            "down-tok",
            bids=(("0.23", "20"),),
            asks=(("0.25", "20"),),
            book_ts=aging_book_ts,
        ),
    )

    abstains, traded = daemon._evaluate_directional(market_state, cycle_id="cycle-f05-stale")

    assert traded is False
    assert abstains >= 1
    assert paper.trades() == ()
    assert any(
        "STALE_BOOK_OR_FEE_AT_ENTRY" in item.reason or "BOOK_STALE" in item.reason
        for item in paper.abstains()
    )


def test_f05_daemon_records_separate_observed_decision_submitted_and_filled_timestamps(
    tmp_path: Path,
) -> None:
    # Entry decision at +100ms, submit at +200ms, fill/reconcile at +300ms
    t_decision = OBS_TIME + timedelta(milliseconds=100)
    t_submit = OBS_TIME + timedelta(milliseconds=200)
    t_fill = OBS_TIME + timedelta(milliseconds=300)
    clock = _SteppingClock([t_decision, t_submit, t_fill, t_fill])
    daemon, paper, discovery = _make_daemon(tmp_path, clock=clock)
    market_state = _state(discovery)

    _, traded = daemon._evaluate_directional(market_state, cycle_id="cycle-f05-timestamps")

    assert traded is True
    trades = paper.trades()
    assert len(trades) == 1
    trade = trades[0]
    assert trade.observed_at == OBS_TIME
    assert trade.payload["observed_at"] == OBS_TIME.isoformat()
    assert trade.payload["decision_at"] == t_decision.isoformat()
    assert trade.payload["submitted_at"] == t_submit.isoformat()
    assert trade.payload["filled_at"] == t_fill.isoformat()

    with sqlite3.connect(tmp_path / "paper.sqlite3") as conn:
        row = conn.execute(
            "SELECT decision_at, submitted_at, filled_at FROM paper_trade_snapshots"
        ).fetchone()
    assert row == (t_decision.isoformat(), t_submit.isoformat(), t_fill.isoformat())


# ---------------------------------------------------------------------------
# F06: Kelly minimum order shares, size_step, book re-simulation, no double div
# ---------------------------------------------------------------------------


def test_f06_kelly_enforces_minimum_order_shares_and_size_step_quantization() -> None:
    policy = KellySizingPolicy(
        kelly_fraction=Decimal("0.25"),
        max_equity_fraction_per_trade=Decimal("0.05"),
        min_stake_usdc=Decimal("0.25"),
        max_stake_usdc=Decimal("2.00"),
    )
    # 1. Small equity ($10) -> max_stake = $0.50 -> at $0.25/share = 2 shares < 5 min_order_shares
    too_small = size_binary_fractional_kelly(
        selected_probability=Decimal("0.40"),
        uncertainty_buffer=Decimal("0.01"),
        all_in_cost_per_share=Decimal("0.25"),
        current_equity_usdc=Decimal("10.00"),
        max_affordable_capital=Decimal("10.00"),
        minimum_order_shares=Decimal("5"),
        size_step=Decimal("0.01"),
        policy=policy,
    )
    assert too_small.approved is False
    assert too_small.reason == "KELLY_STAKE_BELOW_MIN_ORDER_SIZE"
    assert too_small.target_shares == Decimal("0")

    # 2. Valid size is quantized down to exact size_step (0.01) and stake == shares * cost
    quantized = size_binary_fractional_kelly(
        selected_probability=Decimal("0.41"),
        uncertainty_buffer=Decimal("0.01"),
        all_in_cost_per_share=Decimal("0.27"),
        current_equity_usdc=Decimal("40.00"),
        max_affordable_capital=Decimal("40.00"),
        minimum_order_shares=Decimal("5"),
        size_step=Decimal("0.01"),
        policy=policy,
    )
    assert quantized.approved is True
    assert quantized.target_shares >= Decimal("5")
    assert quantized.target_shares == quantized.target_shares.quantize(Decimal("0.01"))
    assert quantized.target_stake_usdc == (quantized.target_shares * Decimal("0.27"))


def test_f06_daemon_abstains_when_multi_level_resimulation_destroys_edge(tmp_path: Path) -> None:
    # Top ask has 5 shares at 0.25 (probe net edge ~0.1256 after V2 fees >= min_net_edge 0.12),
    # while the next ask level is 0.30. Kelly sizes ~6.6 shares, sweeping into 0.30 and pushing
    # average all-in cost above 0.27 -> final net edge < 0.12 -> MUST ABSTAIN!
    clock = _SteppingClock([OBS_TIME])
    daemon, paper, discovery = _make_daemon(tmp_path, clock=clock, min_net_edge=0.12)
    steep_down_book = _book(
        "down-tok",
        bids=(("0.23", "20"),),
        asks=(("0.25", "5"), ("0.30", "50")),
        min_order_size="5",
    )
    market_state = _state(discovery, down_book=steep_down_book)

    abstains, traded = daemon._evaluate_directional(market_state, cycle_id="cycle-f06-resim")

    assert traded is False
    assert abstains >= 1
    assert paper.trades() == ()
    assert any(
        "NET_EDGE_BELOW_MINIMUM_AFTER_RESIZE" in item.reason for item in paper.abstains()
    )


def test_f06_daemon_abstains_when_venue_min_shares_exceeds_budget_and_fixes_ev_formula(
    tmp_path: Path,
) -> None:
    # Part A: Venue requires 50 shares minimum; at $0.25 that's $12.50 > $2.00 max stake -> ABSTAIN
    clock = _SteppingClock([OBS_TIME])
    daemon, paper, discovery = _make_daemon(tmp_path, clock=clock)
    high_min_book = _book(
        "down-tok",
        bids=(("0.23", "100"),),
        asks=(("0.25", "100"),),
        min_order_size="50",
    )
    _, traded_blocked = daemon._evaluate_directional(
        _state(discovery, down_book=high_min_book),
        cycle_id="cycle-f06-min-size",
    )
    assert traded_blocked is False
    assert paper.trades() == ()
    assert any("KELLY_STAKE_BELOW_MIN_ORDER_SIZE" in item.reason for item in paper.abstains())

    # Part B: Valid execution uses expected_net_value = final_net_edge * shares (no double div)
    valid_book = _book(
        "down-tok",
        bids=(("0.23", "100"),),
        asks=(("0.25", "100"),),
        min_order_size="5",
    )
    _, traded_ok = daemon._evaluate_directional(
        _state(discovery, down_book=valid_book),
        cycle_id="cycle-f06-ok",
    )
    assert traded_ok is True
    trade = paper.trades()[0]
    qty = Decimal(str(trade.payload["shares"]))
    net_edge = Decimal(str(trade.payload["net_edge"]))
    expected_net_value = Decimal(str(trade.payload["expected_net_value"]))
    assert qty >= Decimal("5")
    assert qty == qty.quantize(Decimal("0.01"))
    assert expected_net_value == net_edge * qty


# ---------------------------------------------------------------------------
# F07: UTC day-bounded daily realized PnL vs cumulative PnL
# ---------------------------------------------------------------------------


def test_f07_daily_loss_limit_uses_utc_settlement_day_not_cumulative_pnl(tmp_path: Path) -> None:
    day1_open = datetime(2026, 7, 1, 23, 50, 0, tzinfo=UTC)
    day1_settle = datetime(2026, 7, 1, 23, 55, 0, tzinfo=UTC)
    day2_open = datetime(2026, 7, 2, 0, 1, 0, tzinfo=UTC)
    day2_settle = datetime(2026, 7, 2, 0, 6, 0, tzinfo=UTC)
    day2_check = datetime(2026, 7, 2, 0, 10, 0, tzinfo=UTC)
    day3_check = datetime(2026, 7, 3, 0, 10, 0, tzinfo=UTC)

    daemon, paper, _ = _make_daemon(tmp_path, clock=_SteppingClock([day2_check]))

    # Yesterday: +$20.00 settled win
    paper.save_trade_snapshot(
        trade_id="trade-day1-win",
        decision_id="dec-day1",
        strategy="DIRECTIONAL_EDGE",
        asset="BTC",
        horizon="5m",
        condition_id="cond-day1",
        side="DOWN",
        status="SETTLED",
        observed_at=day1_open,
        payload={"stake": "20.00", "realized_pnl": "20.00"},
    )
    paper.save_settlement_once(
        settlement_id="settle-day1",
        trade_id="trade-day1-win",
        condition_id="cond-day1",
        official_winning_side="DOWN",
        selected_side="DOWN",
        settlement_source_kind="OFFICIAL",
        settlement_source="chainlink-btc-usd",
        official_resolved_at=day1_settle,
        official_resolution_observed_at=day1_settle,
        settled_at=day1_settle,
        filled_shares=Decimal("40"),
        cost_basis_usdc=Decimal("20.00"),
        payout_usdc=Decimal("40.00"),
        realized_paper_pnl=Decimal("20.00"),
        win_loss="WIN",
        evidence_hash="evhash-day1",
        payload={},
    )

    # Today: -$5.00 settled loss (exceeds 10% of $40 = $4.00 daily loss limit)
    paper.save_trade_snapshot(
        trade_id="trade-day2-loss",
        decision_id="dec-day2",
        strategy="DIRECTIONAL_EDGE",
        asset="BTC",
        horizon="5m",
        condition_id="cond-day2",
        side="DOWN",
        status="SETTLED",
        observed_at=day2_open,
        payload={"stake": "5.00", "realized_pnl": "-5.00"},
    )
    paper.save_settlement_once(
        settlement_id="settle-day2",
        trade_id="trade-day2-loss",
        condition_id="cond-day2",
        official_winning_side="UP",
        selected_side="DOWN",
        settlement_source_kind="OFFICIAL",
        settlement_source="chainlink-btc-usd",
        official_resolved_at=day2_settle,
        official_resolution_observed_at=day2_settle,
        settled_at=day2_settle,
        filled_shares=Decimal("20"),
        cost_basis_usdc=Decimal("5.00"),
        payout_usdc=Decimal("0.00"),
        realized_paper_pnl=Decimal("-5.00"),
        win_loss="LOSS",
        evidence_hash="evhash-day2",
        payload={},
    )

    summary_day2 = paper.summary(initial_equity=Decimal("40.00"), now=day2_check)
    assert Decimal(str(summary_day2["realized_pnl"])) == Decimal("15.00")
    assert Decimal(str(summary_day2["realized_pnl_today"])) == Decimal("-5.00")
    assert Decimal(str(summary_day2["directional_realized_pnl_today"])) == Decimal("-5.00")
    assert summary_day2["daily_pnl_utc_day"] == "2026-07-02"

    # Risk engine on day 2 must reject with DAILY_LOSS_LIMIT despite cumulative +$15 PnL
    portfolio_day2 = daemon._portfolio_state_from_paper(
        day2_check,
        realized_pnl_key="directional_realized_pnl_today",
    )
    assert portfolio_day2.realized_pnl_today == Decimal("-5.00")

    mkt = _market()
    lineage = EventLineage(DataSource.POLYMARKET_GAMMA, day2_check, day2_check, day2_check, 1)
    discovery = MarketDiscovery(
        "ev-f07",
        "btc-updown-5m-f07",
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
    st = _state(
        discovery,
        up_book=_book("up-tok", bids=(("0.71", "20"),), asks=(("0.72", "20"),), book_ts=day2_check),
        down_book=_book(
            "down-tok", bids=(("0.23", "20"),), asks=(("0.25", "20"),), book_ts=day2_check
        ),
        fee=_fee(fee_ts=day2_check),
        observed_at=day2_check,
    )
    cand = StrategyCandidate(
        candidate_id="cand-f07",
        strategy=StrategyKind.DIRECTIONAL_EDGE,
        market_id=mkt.market_id,
        required_capital=Decimal("1.25"),
        expected_net_value=Decimal("0.70"),
        quality_score=Decimal("0.14"),
        created_at=day2_check,
        expires_at=day2_check + timedelta(seconds=5),
        outcome_side=OutcomeSide.DOWN,
    )
    decision = _risk_decision(
        cand,
        mkt,
        st,
        portfolio_state=portfolio_day2,
        approved_id="risk-f07",
        assessed_at=day2_check,
    )
    assert decision.approved is False
    assert "DAILY_LOSS_LIMIT" in decision.reason_codes

    # Next UTC day (2026-07-03): daily realized PnL resets to 0
    summary_day3 = paper.summary(initial_equity=Decimal("40.00"), now=day3_check)
    assert Decimal(str(summary_day3["realized_pnl"])) == Decimal("15.00")
    assert Decimal(str(summary_day3["realized_pnl_today"])) == Decimal("0")
    assert summary_day3["daily_pnl_utc_day"] == "2026-07-03"


# ---------------------------------------------------------------------------
# EXTRA-1: Partial fill (fill_fraction < 1) rejected across daemon & evaluators
# ---------------------------------------------------------------------------


def test_extra1_partial_fill_rejected_in_daemon_and_all_evaluators(tmp_path: Path) -> None:
    thin_book = _book(
        "up-tok",
        bids=(("0.48", "2"),),
        asks=(("0.50", "2"),),
        min_order_size="5",
    )
    full_book = _book(
        "down-tok",
        bids=(("0.48", "20"),),
        asks=(("0.50", "20"),),
        min_order_size="5",
    )
    policy = PricingPolicy(
        max_book_age=timedelta(seconds=30),
        max_fee_age=timedelta(seconds=30),
        slippage_buffer_bps=Decimal("0"),
        fee_buffer_bps=Decimal("0"),
    )
    partial_sim = simulate_depth(
        thin_book,
        _fee(),
        side=OrderSide.BUY,
        requested_quantity=Decimal("5"),
        limit_price=Decimal("1"),
        role=LiquidityRole.TAKER,
        observed_at=OBS_TIME,
        policy=policy,
    )
    full_sim = simulate_depth(
        full_book,
        _fee(),
        side=OrderSide.BUY,
        requested_quantity=Decimal("5"),
        limit_price=Decimal("1"),
        role=LiquidityRole.TAKER,
        observed_at=OBS_TIME,
        policy=policy,
    )
    assert partial_sim.fill_fraction == Decimal("0.4")
    assert full_sim.fill_fraction == Decimal("1")

    # 1. Daemon helpers
    assert _pricing_cost_payload(partial_sim) is None
    assert _pricing_cost_float(partial_sim) is None
    assert _pricing_cost_float(full_sim) is not None
    assert (
        _prospective_side_pricing_reason(
            book=thin_book,
            fee=_fee(),
            pricing=partial_sim,
            directional_pricing_status="EXECUTABLE_PRICING_READY",
        )
        == "PARTIAL_FILL_DEPTH_INSUFFICIENT"
    )
    mkt = _market()
    lineage = EventLineage(DataSource.POLYMARKET_GAMMA, OBS_TIME, OBS_TIME, OBS_TIME, 1)
    discovery = MarketDiscovery(
        "ev-extra1",
        "btc-updown-5m-extra1",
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
    market_state = _state(discovery, up_book=thin_book, down_book=full_book)
    val_payload = _checkpoint_valuation_pricing(
        market_state,
        up_pricing=partial_sim,
        down_pricing=full_sim,
        pricing_status="EXECUTABLE_PRICING_READY",
    )
    assert val_payload["up_all_in_cost"] is None
    assert Decimal(str(val_payload["up_fill_fraction"])) == Decimal("0.4")
    assert val_payload["down_all_in_cost"] is not None
    assert Decimal(str(val_payload["down_fill_fraction"])) == Decimal("1")

    # 2. five_minute_trainer TwoSidedValuation rejects partial fill even if cost string existed
    val = _extract_two_sided_valuation(
        {
            "valuation_pricing": {
                "up_all_in_cost": 0.50,
                "down_all_in_cost": 0.50,
                "implied_p_up_mid": 0.50,
                "up_fill_fraction": 0.4,
                "down_fill_fraction": 1.0,
            }
        }
    )
    assert val.both_sides_priced is False

    # 3. five_minute_burn_in corpus pricing coverage excludes partial-fill rows
    corpus_path = tmp_path / "corpus.sqlite3"
    corpus = SQLiteDirectionalCorpusRepository(corpus_path)
    corpus.initialize()
    corpus.save_checkpoint_observation(
        checkpoint_id="cp-partial",
        asset=Asset.BTC,
        horizon=Horizon.FIVE_MINUTES,
        condition_id="cond-partial",
        checkpoint_target_tte_seconds=60,
        feature_schema_version=DIRECTIONAL_FEATURE_SCHEMA_V2,
        observed_at=OBS_TIME,
        actual_tte_seconds=60,
        payload={
            "valuation_pricing": {
                "up_all_in_cost": 0.50,
                "down_all_in_cost": 0.50,
                "up_fill_fraction": 0.4,
                "down_fill_fraction": 1.0,
            }
        },
    )
    stats = _read_corpus_5m_stats(corpus_path)
    assert stats["BTC"]["pricing_coverage"] == 0.0

    # 4. sol5m_go_no_go _extract_executable_cost rejects partial fill
    assert _extract_executable_cost({"all_in_cost_per_share": 0.48, "fill_fraction": 0.5}) is None
    assert _extract_executable_cost({"all_in_cost_per_share": 0.48, "fill_fraction": 1.0}) == 0.48

    # 5. sol5m_prospective excludes rows whose diagnostics show partial fill
    corpus.save_sol5m_prospective_evidence(
        evidence_id="ev-partial-1",
        condition_id="cond-prosp-1",
        market_id="mkt-prosp-1",
        checkpoint_target_tte_seconds=45,
        evidence_schema_version=SOL5M_PROSPECTIVE_EVIDENCE_SCHEMA_VERSION,
        feature_schema_version=DIRECTIONAL_FEATURE_SCHEMA_V2,
        model_id="sol5m-model",
        model_artifact_checksum="abc123",
        observed_at=OBS_TIME,
        actual_tte_seconds=45,
        predicted_side="UP",
        raw_model_probability=0.62,
        calibrated_probability=0.60,
        selected_probability=0.60,
        selected_side_executable_cost=0.50,
        up_executable_cost=0.50,
        down_executable_cost=0.50,
        pricing_status="CHECKPOINT_EXECUTABLE_PRICING_READY",
        prediction_status="VALID",
        prediction_failure_reason=None,
        pricing_failure_reason=None,
        label_status="UNLABELED",
        economic_eligible=True,
        valid_capture_start=OBS_TIME,
        timing_status="CHECKPOINT_45S_WITHIN_TOLERANCE",
        payload={
            "pricing_diagnostics": {
                "up": {"fill_fraction": "0.4"},
                "down": {"fill_fraction": "1"},
            }
        },
    )
    corpus.attach_verified_outcome_to_condition_once(
        condition_id="cond-prosp-1",
        outcome={"settlement_source_kind": "OFFICIAL", "outcome_up": True},
        official_resolved_at=WINDOW_END,
        attached_at=WINDOW_END + timedelta(seconds=10),
    )
    prosp_result = run_sol5m_prospective_evaluation(corpus_path)
    assert prosp_result.labeled_unique_conditions == 1
    assert prosp_result.priced_labeled_conditions == 0


# ---------------------------------------------------------------------------
# EXTRA-2: Atomic single-transaction persistence + idempotent migration
# ---------------------------------------------------------------------------


def test_extra2_atomic_persistence_rolls_back_all_tables_on_snapshot_failure(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "paper_atomic.sqlite3"
    paper = SQLitePaperRepository(db_path)
    paper.initialize()

    # Inject a failure when inserting into paper_trade_snapshots to simulate a crash/error
    # between execution recording and snapshot recording.
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            CREATE TRIGGER fail_snapshot_insert
            BEFORE INSERT ON paper_trade_snapshots
            BEGIN
                SELECT RAISE(ABORT, 'SIMULATED_SNAPSHOT_CRASH');
            END;
            """
        )

    intent = OrderIntent(
        client_order_id="order-atomic-1",
        candidate_id="cand-atomic-1",
        strategy=StrategyKind.DIRECTIONAL_EDGE,
        market_id="mkt-atomic-1",
        token_id="down-tok",
        side=OrderSide.BUY,
        quantity=Decimal("5"),
        limit_price=Decimal("0.25"),
        time_in_force=TimeInForce.FOK,
        created_at=OBS_TIME,
        expires_at=OBS_TIME + timedelta(seconds=5),
    )
    plan = ExecutionPlan(
        plan_id="plan-atomic-1",
        decision_id="dec-atomic-1",
        risk_decision_id="risk-atomic-1",
        mode=TradingMode.PAPER,
        intents=(intent,),
        idempotency_key="idem-atomic-1",
        created_at=OBS_TIME,
        expires_at=OBS_TIME + timedelta(seconds=5),
    )
    evidence = (
        PaperFillEvidence(
            client_order_id="order-atomic-1",
            filled_quantity=Decimal("5"),
            average_price=Decimal("0.25"),
            fee=Decimal("0.01"),
            source_ts=OBS_TIME,
            recv_ts=OBS_TIME,
        ),
    )
    gateway = PaperGateway(paper)

    with pytest.raises(sqlite3.IntegrityError, match="SIMULATED_SNAPSHOT_CRASH"):
        gateway.execute_with_trade_snapshot(
            plan,
            evidence,
            now=OBS_TIME,
            kill_switch_active=False,
            ledger_reconciled=True,
            strategy=StrategyKind.DIRECTIONAL_EDGE.value,
            asset=Asset.BTC.value,
            horizon=Horizon.FIVE_MINUTES.value,
            condition_id="cond-atomic-1",
            side="DOWN",
            trade_payload={"stake": "1.26"},
            observed_at=OBS_TIME,
            decision_at=OBS_TIME,
            submitted_at=OBS_TIME,
            filled_at=OBS_TIME,
        )

    # ZERO orphaned rows in ANY table!
    with sqlite3.connect(db_path) as conn:
        exec_count = conn.execute("SELECT COUNT(*) FROM paper_executions").fetchone()[0]
        audit_count = conn.execute("SELECT COUNT(*) FROM audit_events").fetchone()[0]
        snap_count = conn.execute("SELECT COUNT(*) FROM paper_trade_snapshots").fetchone()[0]
    assert exec_count == 0
    assert audit_count == 0
    assert snap_count == 0


def test_extra2_additive_migration_is_idempotent_and_preserves_legacy_rows(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "legacy_paper.sqlite3"
    # Build exact legacy schema WITHOUT decision_at, submitted_at, filled_at
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            CREATE TABLE paper_trade_snapshots (
                trade_id TEXT PRIMARY KEY,
                decision_id TEXT NOT NULL,
                strategy TEXT NOT NULL,
                asset TEXT NOT NULL,
                horizon TEXT NOT NULL,
                condition_id TEXT NOT NULL,
                side TEXT NOT NULL,
                status TEXT NOT NULL,
                label TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                observed_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            INSERT INTO paper_trade_snapshots (
                trade_id, decision_id, strategy, asset, horizon, condition_id,
                side, status, label, payload_json, observed_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "legacy-trade-1",
                "dec-legacy-1",
                "DIRECTIONAL_EDGE",
                "BTC",
                "5m",
                "cond-legacy",
                "UP",
                "SETTLED",
                "PAPER / SHADOW — NO REAL ORDER",
                json.dumps({"stake": "1.00", "realized_pnl": "0.50"}),
                OBS_TIME.isoformat(),
            ),
        )

    repo = SQLitePaperRepository(db_path)
    # Run initialize() twice to verify idempotency
    repo.initialize()
    repo.initialize()

    with sqlite3.connect(db_path) as conn:
        cols = {
            str(row[1])
            for row in conn.execute("PRAGMA table_info(paper_trade_snapshots)").fetchall()
        }
        legacy_row = conn.execute(
            """
            SELECT trade_id, decision_at, submitted_at, filled_at
            FROM paper_trade_snapshots WHERE trade_id='legacy-trade-1'
            """
        ).fetchone()
    assert {"decision_at", "submitted_at", "filled_at"}.issubset(cols)
    assert legacy_row == ("legacy-trade-1", None, None, None)

    # Existing legacy row is still readable via repository API
    trades = repo.trades()
    assert len(trades) == 1
    assert trades[0].trade_id == "legacy-trade-1"
