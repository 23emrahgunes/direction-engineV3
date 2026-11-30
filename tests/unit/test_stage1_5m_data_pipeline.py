"""Stage 1 unit & regression tests: clean 5m data, checkpoint pricing, and v2 features."""

from __future__ import annotations

import asyncio
import math
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from direction_engine_v3.adapters.polymarket.market_data import parse_fee_rate
from direction_engine_v3.domain import (
    Asset,
    Horizon,
    Market,
    MarketToken,
    OfficialReference,
    OutcomeSide,
    ProxyReference,
)
from direction_engine_v3.features import (
    DIRECTIONAL_FEATURE_SCHEMA_V2,
    ExternalDirectionalSnapshot,
    ExternalTemporalState,
    build_directional_features,
)
from direction_engine_v3.market_data import (
    ChainlinkTwap,
    DataSource,
    EventLineage,
    MarketBucket,
    MarketDiscovery,
    PolymarketBook,
    PolymarketLevel,
    PriceToBeatRecord,
    ReferenceFreshnessPolicy,
    SettlementMetadata,
    SettlementMethod,
    SQLitePriceToBeatRepository,
)
from direction_engine_v3.market_data.binance_runtime import (
    BinanceExternalCollector,
    parse_rest_aggregate_trades_batch,
    parse_rest_depth_l5,
)
from direction_engine_v3.market_data.official_runtime import (
    BinanceHourlyOfficialCollector,
    ChainlinkTwapCollector,
    OfficialPriceToBeatService,
)
from direction_engine_v3.pricing import LiquidityRole, quote_fee
from direction_engine_v3.shadow import (
    ShadowDaemon,
    ShadowMarketState,
    SQLiteShadowRepository,
    new_evidence_window,
)
from direction_engine_v3.shadow.daemon import PublicShadowDataClient
from direction_engine_v3.storage import SQLiteDirectionalCorpusRepository, SQLitePaperRepository

START = datetime(2026, 10, 10, 12, 0, 0, tzinfo=UTC)
NOW = START + timedelta(minutes=4, seconds=15)  # 45s TTE
CHAINLINK_SOL = "https://data.chain.link/streams/sol-usd-twap-60s-streams"


class _StaticClock:
    def __init__(self, current: datetime = NOW) -> None:
        self._now = current
        self._mono = 1_000_000

    def utc_now(self) -> datetime:
        return self._now

    def monotonic_ns(self) -> int:
        self._mono += 1_000
        return self._mono


class _FakeTransport:
    def __init__(self, *, depth_calls: list[str], trade_calls: list[str]) -> None:
        self.depth_calls = depth_calls
        self.trade_calls = trade_calls

    async def get_json(
        self, url: str, *, params: dict[str, str] | None = None
    ) -> object:
        symbol = (params or {}).get("symbol", "SOLUSDT")
        if "depth" in url:
            self.depth_calls.append(symbol)
            return {
                "lastUpdateId": 5001,
                "bids": [
                    ["150.00", "20.0"],
                    ["149.99", "30.0"],
                    ["149.98", "10.0"],
                    ["149.97", "10.0"],
                    ["149.96", "10.0"],
                ],
                "asks": [
                    ["150.02", "10.0"],
                    ["150.03", "10.0"],
                    ["150.04", "10.0"],
                    ["150.05", "5.0"],
                    ["150.06", "5.0"],
                ],
            }
        if "aggTrades" in url:
            self.trade_calls.append(f"{symbol}:limit={(params or {}).get('limit')}")
            ts_ms = int((NOW - timedelta(seconds=5)).timestamp() * 1000)
            return [
                {"a": 1001, "p": "150.01", "q": "10.0", "T": ts_ms - 2000, "m": False},
                {"a": 1002, "p": "150.02", "q": "5.0", "T": ts_ms - 1000, "m": False},
                {"a": 1003, "p": "150.00", "q": "5.0", "T": ts_ms, "m": True},
            ]
        raise AssertionError(f"unexpected URL {url}")


def _sol_5m_market() -> Market:
    return Market(
        "market-sol-5m",
        "cond-sol-5m",
        Asset.SOL,
        Horizon.FIVE_MINUTES,
        (MarketToken("tok-up", OutcomeSide.UP), MarketToken("tok-down", OutcomeSide.DOWN)),
        START,
        START + timedelta(minutes=5),
        CHAINLINK_SOL,
    )


def _sol_discovery(market: Market) -> MarketDiscovery:
    lineage = EventLineage(DataSource.POLYMARKET_GAMMA, NOW, NOW, NOW, 1)
    return MarketDiscovery(
        market=market,
        event_id="evt-sol-5m",
        slug="sol-updown-5m-1791633600",
        question="Will SOL close up in 5m?",
        settlement=SettlementMetadata(
            market.market_id,
            market.condition_id,
            CHAINLINK_SOL,
            "Chainlink 60s TWAP",
            SettlementMethod.CHAINLINK_TWAP,
            "sol-5m-twap-60",
            Asset.SOL,
            Horizon.FIVE_MINUTES,
            60,
            "1",
            lineage,
        ),
    )


def test_binance_collector_eliminates_cross_horizon_pollution_and_parses_l5_and_perp() -> None:
    clock: Any = _StaticClock(NOW)
    feature_state = ExternalTemporalState(
        max_age=timedelta(seconds=180),
        minimum_points=3,
        deduplicate_source_identities=True,
    )
    depth_calls: list[str] = []
    trade_calls: list[str] = []
    transport = _FakeTransport(depth_calls=depth_calls, trade_calls=trade_calls)
    collector = BinanceExternalCollector(
        transport,  # type: ignore[arg-type]
        clock,
        feature_state=feature_state,
        assets=(Asset.SOL, Asset.BTC),
    )

    # Bootstrap local books with initial REST snapshots before sequential WS deltas.
    sol_init_ts = NOW - timedelta(seconds=70)
    btc_init_ts = NOW - timedelta(seconds=70)
    collector.apply_rest_depth_snapshot(
        Asset.SOL,
        {
            "lastUpdateId": 4899,
            "bids": [["149.70", "15.0"], ["149.68", "10.0"]],
            "asks": [["150.10", "10.0"], ["150.12", "10.0"]],
        },
        recv_ts=sol_init_ts,
        normalized_ts=sol_init_ts,
        recv_monotonic_ns=1,
    )
    collector.apply_rest_depth_snapshot(
        Asset.BTC,
        {
            "lastUpdateId": 9899,
            "bids": [["79900.0", "5.0"], ["79890.0", "5.0"]],
            "asks": [["80200.0", "5.0"], ["80210.0", "5.0"]],
        },
        recv_ts=btc_init_ts,
        normalized_ts=btc_init_ts,
        recv_monotonic_ns=1,
    )
    # Inject two sequential WS diff-depth deltas + one perp trade.
    for idx, (offset_s, price_str) in enumerate(((40, "149.80"), (20, "149.90"))):
        ts_ms = int((NOW - timedelta(seconds=offset_s)).timestamp() * 1000)
        collector.ingest_ws_spot_depth(
            Asset.SOL,
            {
                "e": "depthUpdate",
                "E": ts_ms,
                "s": "SOLUSDT",
                "U": 4900 + idx,
                "u": 4900 + idx,
                "b": [[price_str, "15.0"]],
                "a": [[str(Decimal(price_str) + Decimal("0.22")), "10.0"]],
            },
        )
        collector.ingest_ws_spot_depth(
            Asset.BTC,
            {
                "e": "depthUpdate",
                "E": ts_ms,
                "s": "BTCUSDT",
                "U": 9900 + idx,
                "u": 9900 + idx,
                "b": [[str(Decimal("80000") + Decimal(idx * 100)), "5.0"]],
                "a": [[str(Decimal("80150") + Decimal(idx * 10)), "5.0"]],
            },
        )
    collector.ingest_ws_perp_trade(
        Asset.SOL,
        {
            "e": "aggTrade",
            "E": int((NOW - timedelta(seconds=2)).timestamp() * 1000),
            "s": "SOLUSDT",
            "a": 88001,
            "p": "150.16",
            "q": "12.0",
            "m": False,
        },
    )

    # Fetch REST snapshot ONCE per asset (shared across 5m/15m/1h).
    snapshots = asyncio.run(collector.collect_all_assets(now=NOW, max_ws_age=timedelta(seconds=5)))
    assert depth_calls.count("SOLUSDT") == 1
    assert trade_calls.count("SOLUSDT:limit=100") == 1
    sol_snap = snapshots[Asset.SOL]
    assert sol_snap.book_imbalance_l5 == Decimal("40.0") / Decimal("120.0")
    assert len(sol_snap.trades) == 3

    proxy = sol_snap.proxy_reference_for_market("market-sol-5m")
    assert proxy is not None
    result = feature_state.build_snapshot(asset=Asset.SOL, current_reference=proxy, observed_at=NOW)
    assert result.reason == "FEATURES_READY"
    assert result.snapshot is not None
    assert result.diagnostics["duplicate_book_source_identity_count"] == 0
    assert result.diagnostics["duplicate_trade_source_identity_count"] == 0
    assert result.snapshot.book_imbalance_l5 == Decimal("40.0") / Decimal("120.0")
    # 10 + 5 buy volume vs 5 sell volume -> (15 - 5) / 20 = 0.5
    assert result.snapshot.trade_imbalance_30s == Decimal("0.5")
    # real_spot_perp_basis = (150.16 - 150.01) / 150.01 > 0
    assert result.snapshot.real_spot_perp_basis is not None
    assert result.snapshot.real_spot_perp_basis > Decimal("0")
    assert result.snapshot.realized_vol_per_sqrt_sec is not None
    assert result.snapshot.realized_vol_per_sqrt_sec > Decimal("0")
    assert result.snapshot.btc_lead_return_30s is not None


def test_directional_v2_features_compute_twap_lock_and_analytical_binary_fair_prob() -> None:
    market = _sol_5m_market()
    ptb_ref = OfficialReference(
        "ptb-sol",
        market.market_id,
        Asset.SOL,
        Decimal("150.00"),
        CHAINLINK_SOL,
        START,
        START,
        START,
        True,
    )
    ptb = PriceToBeatRecord(market.condition_id, ptb_ref, START, "ptb-1")
    live_twap = OfficialReference(
        "twap-live",
        market.market_id,
        Asset.SOL,
        Decimal("150.30"),
        CHAINLINK_SOL,
        NOW - timedelta(seconds=1),
        NOW,
        NOW - timedelta(seconds=1),
        False,
    )
    proxy = ProxyReference(
        "proxy-live",
        market.market_id,
        Asset.SOL,
        Decimal("150.60"),
        "BINANCE_SPOT_WS",
        NOW - timedelta(seconds=1),
        NOW,
        NOW - timedelta(seconds=1),
    )
    snap = ExternalDirectionalSnapshot(
        current_reference=proxy,
        short_return=Decimal("0.001"),
        medium_return=Decimal("0.003"),
        momentum=Decimal("0.0005"),
        realized_volatility=Decimal("0.002"),
        volatility_acceleration=Decimal("0.0001"),
        spot_perp_basis=Decimal("0"),
        external_book_imbalance=Decimal("0.25"),
        microprice_distance=Decimal("0.0001"),
        trade_imbalance=Decimal("0.40"),
        signal_stability=Decimal("0.85"),
        flip_rate=Decimal("0.15"),
        regime_score=Decimal("0.20"),
        source="external-temporal-state-v1",
        source_ts=NOW - timedelta(seconds=1),
        return_10s=Decimal("0.0008"),
        return_30s=Decimal("0.0020"),
        return_60s=Decimal("0.0035"),
        realized_vol_per_sqrt_sec=Decimal("0.0003"),
        trade_imbalance_30s=Decimal("0.45"),
        book_imbalance_l5=Decimal("0.30"),
        btc_lead_return_30s=Decimal("0.0012"),
        real_spot_perp_basis=Decimal("0.0005"),
    )
    fvec = build_directional_features(
        market,
        ptb,
        snap,
        generated_at=NOW,
        feature_set_version=DIRECTIONAL_FEATURE_SCHEMA_V2,
        official_reference=live_twap,
    )
    fmap = {item.name: item.value for item in fvec.features}
    # At 45s TTE -> (60 - 45) / 60 = 0.25 TWAP lock
    assert fmap["twap_lock_fraction"] == Decimal("0.250000")
    # Official TWAP distance: (150.30 - 150.00) / 150.00 = 0.002
    assert fmap["official_ptb_distance"] == Decimal("0.002")
    # Spot vs TWAP basis: (150.60 - 150.30) / 150.30 > 0
    assert fmap["spot_vs_twap_basis"] > Decimal("0")
    expected_log_m = math.log(150.60 / 150.00)
    assert abs(float(fmap["log_moneyness"]) - expected_log_m) < 1e-6
    expected_z = expected_log_m / (0.0003 * math.sqrt(45.0))
    assert abs(float(fmap["vol_scaled_distance"]) - expected_z) < 1e-4
    assert Decimal("0.90") < fmap["binary_fair_prob_normal"] < Decimal("1.0")
    assert fmap["real_spot_perp_basis"] == Decimal("0.0005")
    assert fmap["btc_lead_return_30s"] == Decimal("0.0012")
    # Ensure ZERO Polymarket/CLOB feature leakage
    for name in fmap:
        assert "polymarket" not in name.lower()
        assert "clob" not in name.lower()


def test_parse_fee_rate_dynamic_crypto_curve_corrects_taker_fee_distortion() -> None:
    # NOW is 2026-10-10 -> post-2026-04-28 Polymarket CLOB V2 crypto curve: 0.072 * p * (1 - p)
    fee_v2 = parse_fee_rate(
        {"base_fee": 1000},
        condition_id="cond-sol-5m",
        token_id="tok-up",
        expected_token_id="tok-up",
        recv_ts=NOW,
        normalized_ts=NOW,
        recv_monotonic_ns=10,
        dynamic_crypto_curve=True,
    )
    assert fee_v2.taker_fee_mode == "dynamic"
    assert fee_v2.rate == Decimal("0.072")
    assert fee_v2.exponent == Decimal("1")
    assert fee_v2.schedule_version == "polymarket-clob-v2-crypto-2026-04-28"
    q_50 = quote_fee(
        fee_v2, quantity=Decimal("10"), price=Decimal("0.50"), role=LiquidityRole.TAKER
    )
    q_85 = quote_fee(
        fee_v2, quantity=Decimal("10"), price=Decimal("0.85"), role=LiquidityRole.TAKER
    )
    # 10 * 0.072 * 0.50 * 0.50 = 0.18000; 10 * 0.072 * 0.85 * 0.15 = 0.09180
    assert q_50.fee_usdc == Decimal("0.18000")
    assert q_85.fee_usdc == Decimal("0.09180")

    # Pre-2026-04-28 historical replay uses V1 crypto curve: 0.25 * (p * (1 - p))^2
    pre_v2 = datetime(2026, 3, 15, 12, 0, tzinfo=UTC)
    fee_v1 = parse_fee_rate(
        {"base_fee": 1000},
        condition_id="cond-sol-5m",
        token_id="tok-up",
        expected_token_id="tok-up",
        recv_ts=pre_v2,
        normalized_ts=pre_v2,
        recv_monotonic_ns=10,
        dynamic_crypto_curve=True,
        effective_at=pre_v2,
    )
    assert fee_v1.rate == Decimal("0.25")
    assert fee_v1.exponent == Decimal("2")
    q_50_v1 = quote_fee(
        fee_v1, quantity=Decimal("10"), price=Decimal("0.50"), role=LiquidityRole.TAKER
    )
    assert q_50_v1.fee_usdc == Decimal("0.15625")


def test_checkpoint_persists_two_sided_valuation_pricing_and_5m_priority_labeling(
    tmp_path: Path,
) -> None:
    paper = SQLitePaperRepository(tmp_path / "paper.sqlite3")
    shadow = SQLiteShadowRepository(tmp_path / "shadow.sqlite3")
    corpus = SQLiteDirectionalCorpusRepository(tmp_path / "corpus.sqlite3")
    paper.initialize()
    shadow.initialize()
    corpus.initialize()

    market = _sol_5m_market()
    discovery = _sol_discovery(market)
    ptb_ref = OfficialReference(
        "ptb-sol",
        market.market_id,
        Asset.SOL,
        Decimal("150.00"),
        CHAINLINK_SOL,
        START,
        START,
        START,
        True,
    )
    ptb = PriceToBeatRecord(market.condition_id, ptb_ref, START, "ptb-1")
    proxy = ProxyReference(
        "proxy-1", market.market_id, Asset.SOL, Decimal("150.30"), "BINANCE_SPOT_WS", NOW, NOW, NOW
    )
    snap = ExternalDirectionalSnapshot(
        current_reference=proxy,
        short_return=Decimal("0.001"),
        medium_return=Decimal("0.002"),
        momentum=Decimal("0.0005"),
        realized_volatility=Decimal("0.002"),
        volatility_acceleration=Decimal("0.0001"),
        spot_perp_basis=Decimal("0"),
        external_book_imbalance=Decimal("0.1"),
        microprice_distance=Decimal("0.0001"),
        trade_imbalance=Decimal("0.2"),
        signal_stability=Decimal("0.85"),
        flip_rate=Decimal("0.15"),
        regime_score=Decimal("0.2"),
        source="external-temporal-state-v1",
        source_ts=NOW,
        realized_vol_per_sqrt_sec=Decimal("0.0003"),
    )
    fvec = build_directional_features(
        market,
        ptb,
        snap,
        generated_at=NOW,
        feature_set_version=DIRECTIONAL_FEATURE_SCHEMA_V2,
    )
    lin = EventLineage(DataSource.POLYMARKET_CLOB, NOW, NOW, NOW, 1)
    up_book = PolymarketBook(
        condition_id=market.condition_id,
        token_id="tok-up",
        bids=(PolymarketLevel(Decimal("0.60"), Decimal("50")),),
        asks=(PolymarketLevel(Decimal("0.62"), Decimal("50")),),
        checksum="h-up",
        minimum_order_size=Decimal("1"),
        tick_size=Decimal("0.01"),
        lineage=lin,
    )
    down_book = PolymarketBook(
        condition_id=market.condition_id,
        token_id="tok-down",
        bids=(PolymarketLevel(Decimal("0.38"), Decimal("50")),),
        asks=(PolymarketLevel(Decimal("0.40"), Decimal("50")),),
        checksum="h-down",
        minimum_order_size=Decimal("1"),
        tick_size=Decimal("0.01"),
        lineage=lin,
    )
    fee = parse_fee_rate(
        {"base_fee": 1000},
        condition_id=market.condition_id,
        token_id="tok-up",
        expected_token_id="tok-up",
        recv_ts=NOW,
        normalized_ts=NOW,
        recv_monotonic_ns=1,
        dynamic_crypto_curve=True,
    )

    class _FixtureClient:
        async def collect_bucket(
            self, bucket: MarketBucket, *, now: datetime
        ) -> ShadowMarketState:
            if bucket == MarketBucket(Asset.SOL, Horizon.FIVE_MINUTES):
                return ShadowMarketState(
                    bucket=bucket,
                    discovery=discovery,
                    up_book=up_book,
                    down_book=down_book,
                    fee_schedule=fee,
                    proxy_reference=proxy,
                    official_reference=ptb_ref,
                    observed_at=NOW,
                    price_to_beat=ptb,
                    directional_features=fvec,
                    ptb_status="PTB_READY",
                    feature_status="FEATURES_READY",
                    up_fee_schedule=fee,
                    down_fee_schedule=fee,
                )
            return ShadowMarketState(
                bucket=bucket,
                discovery=None,
                up_book=None,
                down_book=None,
                fee_schedule=None,
                proxy_reference=None,
                official_reference=None,
                observed_at=NOW,
                unavailable_reason="MARKET_NOT_AVAILABLE",
            )

    window = new_evidence_window(
        aws_user_id="u",
        aws_account="a",
        aws_arn="arn:aws:iam::123456789012:user/test",
        started_at=NOW,
        commit="deadbeef",
    )
    shadow.save_window_once(window_id=window.window_id, payload=window.as_dict(), started_at=NOW)
    clock: Any = _StaticClock(NOW)
    daemon = ShadowDaemon(
        data_client=_FixtureClient(),
        paper_repository=paper,
        shadow_repository=shadow,
        evidence_window=window,
        report_dir=tmp_path,
        directional_corpus_repository=corpus,
        clock=clock,
        poll_seconds=5.0,
    )
    asyncio.run(daemon.run_once())

    cp = corpus.get_checkpoint_by_key(
        condition_id=market.condition_id,
        asset=Asset.SOL,
        horizon=Horizon.FIVE_MINUTES,
        checkpoint_target_tte_seconds=45,
        feature_schema_version=DIRECTIONAL_FEATURE_SCHEMA_V2,
    )
    assert cp is not None
    valuation = cp.payload["valuation_pricing"]
    assert isinstance(valuation, dict)
    assert valuation["pricing_status"] == "EXECUTABLE_PRICE_READY"
    assert valuation["up_all_in_cost"] is not None
    assert valuation["down_all_in_cost"] is not None
    assert valuation["implied_p_up_mid"] is not None
    assert valuation["fee_formula_mode"] == "dynamic"

    quality = corpus.checkpoint_quality_report()
    assert quality["both_sides_priced_rows"] == 1
    assert quality["pricing_coverage_rows"] == "1.0"

    # Also save an older 1h unlabeled checkpoint and verify 5m is prioritized first.
    corpus.save_checkpoint_observation(
        checkpoint_id="cp-1h-old",
        asset=Asset.BTC,
        horizon=Horizon.ONE_HOUR,
        condition_id="cond-btc-1h",
        checkpoint_target_tte_seconds=60,
        feature_schema_version=DIRECTIONAL_FEATURE_SCHEMA_V2,
        observed_at=NOW - timedelta(minutes=30),
        actual_tte_seconds=60,
        payload={"market_id": "m-1h"},
    )
    pending = corpus.pending_checkpoint_label_candidates(now=NOW + timedelta(minutes=5), limit=10)
    assert pending[0].horizon is Horizon.FIVE_MINUTES
    assert pending[1].horizon is Horizon.ONE_HOUR


def test_official_ptb_service_exposes_live_chainlink_reference_and_history(tmp_path: Path) -> None:
    clock: Any = _StaticClock(NOW)
    ptb_repo = SQLitePriceToBeatRepository(tmp_path / "ptb.sqlite3")
    ptb_repo.initialize()
    transport: Any = object()
    chainlink = ChainlinkTwapCollector(transport, clock, assets=(Asset.SOL,))
    hourly = BinanceHourlyOfficialCollector(transport, clock)
    service = OfficialPriceToBeatService(
        repository=ptb_repo,
        chainlink=chainlink,
        binance_hourly=hourly,
        policy=ReferenceFreshnessPolicy(
            max_source_age=timedelta(seconds=120),
            max_receive_latency=timedelta(seconds=120),
            boundary_tolerance=timedelta(seconds=90),
        ),
    )
    for offset in (30, 15, 2):
        ts = NOW - timedelta(seconds=offset)
        lin = EventLineage(DataSource.CHAINLINK_RTDS, ts, ts, ts, offset)
        chainlink._record(ChainlinkTwap(Asset.SOL, Decimal("150.40"), 60, ts, lin))
    recent = chainlink.recent_history(
        Asset.SOL, since=NOW - timedelta(seconds=60), until=NOW
    )
    assert len(recent) == 3
    live_ref = service.latest_official_reference(_sol_discovery(_sol_5m_market()), observed_at=NOW)
    assert live_ref is not None
    assert live_ref.is_price_to_beat is False
    assert live_ref.value == Decimal("150.40")


def test_parse_rest_helpers_handle_l5_and_batch_trades() -> None:
    book, l5 = parse_rest_depth_l5(
        {
            "lastUpdateId": 42,
            "bids": [["100", "5"], ["99", "5"]],
            "asks": [["101", "2"], ["102", "8"]],
        },
        asset=Asset.SOL,
        recv_ts=NOW,
        normalized_ts=NOW,
        recv_monotonic_ns=1,
    )
    assert book.update_id == 42
    assert l5 == Decimal("0")
    earlier_ms = int((NOW - timedelta(seconds=1)).timestamp() * 1000)
    trades = parse_rest_aggregate_trades_batch(
        [
            {"a": 2, "p": "100.5", "q": "3", "T": int(NOW.timestamp() * 1000), "m": False},
            {"a": 1, "p": "100.4", "q": "2", "T": earlier_ms, "m": True},
        ],
        asset=Asset.SOL,
        recv_ts=NOW,
        normalized_ts=NOW,
        recv_monotonic_ns=1,
    )
    assert [t.trade_id for t in trades] == [1, 2]
    assert isinstance(PublicShadowDataClient, type)
