"""Audit remediation tests for Wave 2: F02 (Polymarket Fees) and F17 (PolyBolt v2)."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from direction_engine_v3.adapters.chainlink import (
    POLYBOLT_CHANNEL_TWAP,
    POLYBOLT_CLOSE_AUTH_FAILED,
    POLYBOLT_CLOSE_DRAINING,
    POLYBOLT_CLOSE_POLICY_BREACH,
    POLYBOLT_CLOSE_SLOW_CONSUMER,
    POLYBOLT_WS_URL,
    PolyBoltConnectionError,
    PolyBoltCredentials,
    PolyBoltSequenceTracker,
    parse_polybolt_control_frame,
    parse_polybolt_twap_frame,
    polybolt_auth_frame,
    polybolt_reconnect_decision,
    polybolt_symbol,
    polybolt_twap_subscribe_frame,
)
from direction_engine_v3.adapters.polymarket import parse_fee_rate
from direction_engine_v3.adapters.public_transport import PublicTransport
from direction_engine_v3.domain import Asset, Horizon, Market, MarketToken, OrderSide, OutcomeSide
from direction_engine_v3.market_data import (
    DataSource,
    EventLineage,
    MarketDataSchemaError,
    MarketDiscovery,
    PolymarketBook,
    PolymarketLevel,
    ReferenceFreshnessPolicy,
    SettlementMetadata,
    SettlementMethod,
    SQLitePriceToBeatRepository,
)
from direction_engine_v3.market_data.official_runtime import (
    BinanceHourlyOfficialCollector,
    ChainlinkTwapCollector,
    OfficialPriceToBeatService,
)
from direction_engine_v3.pricing import (
    FEE_FORMULA_VERSION,
    LiquidityRole,
    PricingPolicy,
    quote_fee,
    simulate_depth,
)
from direction_engine_v3.shadow.daemon import _shared_fee_schedule

V1_TIME = datetime(2026, 3, 15, 12, 0, tzinfo=UTC)
V2_TIME = datetime(2026, 5, 1, 12, 0, tzinfo=UTC)


class _FixedClock:
    def __init__(self, now: datetime) -> None:
        self._now = now
        self._mono = 100

    def utc_now(self) -> datetime:
        return self._now

    def monotonic_ns(self) -> int:
        self._mono += 1
        return self._mono


# ---------------------------------------------------------------------------
# F02: Polymarket CLOB V2 crypto fee curve, effective date, provenance & fail-closed
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("asset", [Asset.BTC, Asset.ETH, Asset.SOL, Asset.XRP])
@pytest.mark.parametrize("price_str", ["0.15", "0.25", "0.50", "0.75", "0.85"])
@pytest.mark.parametrize("qty_str", ["5", "20", "100"])
def test_f02_v2_crypto_fee_curve_across_assets_prices_and_sizes(
    asset: Asset,
    price_str: str,
    qty_str: str,
) -> None:
    schedule = parse_fee_rate(
        {"base_fee": 1000},
        condition_id=f"cond-{asset.value.lower()}-5m",
        token_id="tok-up",
        expected_token_id="tok-up",
        recv_ts=V2_TIME,
        normalized_ts=V2_TIME,
        recv_monotonic_ns=1,
        dynamic_crypto_curve=True,
        market_category="crypto",
        effective_at=V2_TIME,
    )
    assert schedule.taker_fee_mode == "dynamic"
    assert schedule.rate == Decimal("0.072")
    assert schedule.exponent == Decimal("1")
    assert schedule.schedule_version == "polymarket-clob-v2-crypto-2026-04-28"

    price = Decimal(price_str)
    qty = Decimal(qty_str)
    quote = quote_fee(schedule, quantity=qty, price=price, role=LiquidityRole.TAKER)
    expected = (qty * Decimal("0.072") * price * (Decimal("1") - price)).quantize(
        Decimal("0.00001")
    )
    assert quote.fee_usdc == expected
    assert quote.schedule_version == schedule.schedule_version
    assert quote.rate == Decimal("0.072")
    assert quote.exponent == Decimal("1")
    assert quote.taker_fee_mode == "dynamic"

    maker_quote = quote_fee(schedule, quantity=qty, price=price, role=LiquidityRole.MAKER)
    assert maker_quote.fee_usdc == Decimal("0")


def test_f02_v2_vs_v1_tail_fee_difference_and_depth_simulation_provenance() -> None:
    v1_sched = parse_fee_rate(
        {"base_fee": 1000},
        condition_id="cond-btc-5m",
        token_id="tok-up",
        expected_token_id="tok-up",
        recv_ts=V1_TIME,
        normalized_ts=V1_TIME,
        recv_monotonic_ns=1,
        dynamic_crypto_curve=True,
        effective_at=V1_TIME,
    )
    v2_sched = parse_fee_rate(
        {"base_fee": 1000},
        condition_id="cond-btc-5m",
        token_id="tok-up",
        expected_token_id="tok-up",
        recv_ts=V2_TIME,
        normalized_ts=V2_TIME,
        recv_monotonic_ns=2,
        dynamic_crypto_curve=True,
        effective_at=V2_TIME,
    )
    # At p=0.85, V2 (0.072*0.85*0.15=0.00918/sh) is more than 2x V1 (0.25*(0.85*0.15)^2=0.004064/sh)
    q_v1 = quote_fee(
        v1_sched, quantity=Decimal("10"), price=Decimal("0.85"), role=LiquidityRole.TAKER
    )
    q_v2 = quote_fee(
        v2_sched, quantity=Decimal("10"), price=Decimal("0.85"), role=LiquidityRole.TAKER
    )
    assert q_v1.fee_usdc == Decimal("0.04064")
    assert q_v2.fee_usdc == Decimal("0.09180")
    assert q_v2.fee_usdc > q_v1.fee_usdc * Decimal("2")

    book = PolymarketBook(
        condition_id="cond-btc-5m",
        token_id="tok-up",
        bids=(PolymarketLevel(Decimal("0.83"), Decimal("50")),),
        asks=(
            PolymarketLevel(Decimal("0.85"), Decimal("10")),
            PolymarketLevel(Decimal("0.87"), Decimal("20")),
        ),
        checksum="chk-1",
        minimum_order_size=Decimal("5"),
        tick_size=Decimal("0.01"),
        lineage=EventLineage(DataSource.POLYMARKET_CLOB, V2_TIME, V2_TIME, V2_TIME, 1),
    )
    policy = PricingPolicy(
        max_book_age=timedelta(seconds=30),
        max_fee_age=timedelta(seconds=30),
        slippage_buffer_bps=Decimal("10"),
        fee_buffer_bps=Decimal("25"),
    )
    sim_small = simulate_depth(
        book,
        v2_sched,
        side=OrderSide.BUY,
        requested_quantity=Decimal("10"),
        limit_price=Decimal("0.90"),
        role=LiquidityRole.TAKER,
        observed_at=V2_TIME,
        policy=policy,
    )
    sim_large = simulate_depth(
        book,
        v2_sched,
        side=OrderSide.BUY,
        requested_quantity=Decimal("20"),
        limit_price=Decimal("0.90"),
        role=LiquidityRole.TAKER,
        observed_at=V2_TIME,
        policy=policy,
    )
    assert sim_small.fee_formula_version == FEE_FORMULA_VERSION
    assert sim_small.fee_schedule_version == "polymarket-clob-v2-crypto-2026-04-28"
    assert sim_small.taker_fee_mode == "dynamic"
    assert sim_small.fee_rate == Decimal("0.072")
    assert sim_small.fee_exponent == Decimal("1")
    assert sim_small.fee_buffer_bps == Decimal("25")
    assert sim_small.fee_schedule_recv_ts == V2_TIME
    # Size change moves into 0.87 ask level, updating total fee and all-in cost per share
    assert sim_large.total_fee_usdc > sim_small.total_fee_usdc
    assert sim_large.all_in_cost_per_share is not None
    assert sim_small.all_in_cost_per_share is not None
    assert sim_large.all_in_cost_per_share > sim_small.all_in_cost_per_share


def test_f02_unknown_or_incompatible_fee_schemas_fail_closed() -> None:
    # Partial dynamic schema (rate without exponent)
    with pytest.raises(MarketDataSchemaError, match="incomplete"):
        parse_fee_rate(
            {"base_fee": 1000, "rate": "0.072"},
            condition_id="cond-1",
            token_id="tok-1",
            expected_token_id="tok-1",
            recv_ts=V2_TIME,
            normalized_ts=V2_TIME,
            recv_monotonic_ns=1,
            dynamic_crypto_curve=True,
        )

    # Unsupported fee_type / fee_mode
    with pytest.raises(MarketDataSchemaError, match="unsupported Polymarket fee_type"):
        parse_fee_rate(
            {"base_fee": 1000, "fee_type": "tier_v99_unknown"},
            condition_id="cond-1",
            token_id="tok-1",
            expected_token_id="tok-1",
            recv_ts=V2_TIME,
            normalized_ts=V2_TIME,
            recv_monotonic_ns=1,
            dynamic_crypto_curve=True,
        )

    # Non-crypto category cannot silently use crypto dynamic curve
    with pytest.raises(MarketDataSchemaError, match="unsupported market_category"):
        parse_fee_rate(
            {"base_fee": 1000},
            condition_id="cond-1",
            token_id="tok-1",
            expected_token_id="tok-1",
            recv_ts=V2_TIME,
            normalized_ts=V2_TIME,
            recv_monotonic_ns=1,
            dynamic_crypto_curve=True,
            market_category="sports",
        )

    # Unexpected base_fee outside verified crypto indicator range
    with pytest.raises(MarketDataSchemaError, match="unexpected base_fee"):
        parse_fee_rate(
            {"base_fee": 2500},
            condition_id="cond-1",
            token_id="tok-1",
            expected_token_id="tok-1",
            recv_ts=V2_TIME,
            normalized_ts=V2_TIME,
            recv_monotonic_ns=1,
            dynamic_crypto_curve=True,
        )

    # _shared_fee_schedule rejects mismatched versions/rates even when base_fee matches
    v1_sched = parse_fee_rate(
        {"base_fee": 1000},
        condition_id="cond-1",
        token_id="tok-up",
        expected_token_id="tok-up",
        recv_ts=V1_TIME,
        normalized_ts=V1_TIME,
        recv_monotonic_ns=1,
        dynamic_crypto_curve=True,
        effective_at=V1_TIME,
    )
    v2_sched = parse_fee_rate(
        {"base_fee": 1000},
        condition_id="cond-1",
        token_id="tok-down",
        expected_token_id="tok-down",
        recv_ts=V2_TIME,
        normalized_ts=V2_TIME,
        recv_monotonic_ns=2,
        dynamic_crypto_curve=True,
        effective_at=V2_TIME,
    )
    assert _shared_fee_schedule(v1_sched, v2_sched) is None
    assert _shared_fee_schedule(v2_sched, v2_sched) == v2_sched


# ---------------------------------------------------------------------------
# F17: PolyBolt v2 protocol, auth redaction, parsing, reconnects & fail-closed
# ---------------------------------------------------------------------------


def test_f17_polybolt_credentials_redaction_and_handshake_frames() -> None:
    assert PolyBoltCredentials.from_env({}) is None
    creds = PolyBoltCredentials(
        api_key="key-secret-1",
        secret="sec-secret-2",
        passphrase="pp-3",
        chainlink_api_key="cl-secret-4",
    )
    assert "key-secret-1" not in repr(creds)
    assert "sec-secret-2" not in repr(creds)
    assert "pp-3" not in str(creds)
    assert "cl-secret-4" not in repr(creds)

    auth = polybolt_auth_frame(creds, rid="a1")
    assert auth["op"] == "auth"
    assert auth["rid"] == "a1"
    assert isinstance(auth["auth"], dict)
    assert auth["auth"]["apiKey"] == "key-secret-1"
    assert auth["chainlink_api_key"] == "cl-secret-4"
    assert "chainlink_api_key" not in auth["auth"]

    sub = polybolt_twap_subscribe_frame(
        [Asset.BTC, Asset.ETH, Asset.SOL, Asset.XRP], window_seconds=60
    )
    assert sub["op"] == "subscribe"
    subs = sub["subscriptions"]
    assert isinstance(subs, list) and len(subs) == 4
    assert [s["filter"]["symbol"] for s in subs] == ["btcusd", "ethusd", "solusd", "xrpusd"]
    assert all(s["filter"]["provider"] == "chainlink" for s in subs)
    assert all(s["channel"] == POLYBOLT_CHANNEL_TWAP for s in subs)
    assert polybolt_symbol(Asset.SOL) == "solusd"

    # 30s window removed in PolyBolt v2
    with pytest.raises(ValueError, match="60-second"):
        polybolt_twap_subscribe_frame([Asset.BTC], window_seconds=30)

    # Non-Chainlink provider rejected
    with pytest.raises(ValueError, match="chainlink"):
        polybolt_twap_subscribe_frame([Asset.BTC], provider="binance")


def test_f17_polybolt_snapshot_live_exact_decimal_and_fail_closed_validation() -> None:
    src_ms = int((V2_TIME - timedelta(seconds=2)).timestamp() * 1000)
    pub_ms = int(V2_TIME.timestamp() * 1000)

    snapshot_raw = {
        "v": 1,
        "channel": "price.crypto.twap",
        "seq": 1,
        "ts": pub_ms,
        "snapshot": True,
        "payload": {
            "symbol": "solusd",
            "source": "chainlink",
            "window_seconds": 60,
            "data": [
                {
                    "timestamp": src_ms,
                    "value": 150.25,
                    "full_accuracy_value": "150.25123456789",
                }
            ],
        },
    }
    parsed_snap = parse_polybolt_twap_frame(
        snapshot_raw,
        recv_ts=V2_TIME,
        normalized_ts=V2_TIME,
        recv_monotonic_ns=10,
    )
    assert parsed_snap.is_snapshot is True
    assert parsed_snap.asset is Asset.SOL
    assert len(parsed_snap.twaps) == 1
    twap = parsed_snap.twaps[0]
    assert twap.value == Decimal("150.25123456789")
    assert twap.lineage.source is DataSource.CHAINLINK_POLYBOLT
    assert twap.lineage.source_ts == V2_TIME - timedelta(seconds=2)
    assert twap.publisher_ts == V2_TIME

    # Live frame with dropped count
    live_raw = {
        "v": 1,
        "channel": "price.crypto.twap",
        "seq": 4,
        "ts": pub_ms,
        "dropped": 2,
        "payload": {
            "symbol": "btcusd",
            "source": "chainlink",
            "timestamp": src_ms,
            "value": 90000.5,
            "full_accuracy_value": "90000.50012345",
        },
    }
    parsed_live = parse_polybolt_twap_frame(
        live_raw,
        recv_ts=V2_TIME,
        normalized_ts=V2_TIME,
        recv_monotonic_ns=11,
    )
    assert parsed_live.is_snapshot is False
    assert parsed_live.dropped == 2
    assert parsed_live.twaps[0].value == Decimal("90000.50012345")

    tracker = PolyBoltSequenceTracker()
    assert tracker.observe(seq=1, dropped=0) == 0
    assert tracker.observe(seq=4, dropped=2) == 2
    assert tracker.gap_count == 2
    assert tracker.dropped_total == 2

    # Reject non-Chainlink provider (e.g. binance) fail-closed
    bad_provider = dict(live_raw)
    bad_provider["payload"] = dict(live_raw["payload"], source="binance")
    with pytest.raises(MarketDataSchemaError, match="provider mismatch"):
        parse_polybolt_twap_frame(
            bad_provider, recv_ts=V2_TIME, normalized_ts=V2_TIME, recv_monotonic_ns=12
        )

    # Reject legacy E18 integer passed as full_accuracy_value (diverges wildly from value)
    bad_e18 = dict(live_raw)
    bad_e18["payload"] = dict(
        live_raw["payload"], full_accuracy_value="90000500000000000000000"
    )
    with pytest.raises(MarketDataSchemaError, match="diverges"):
        parse_polybolt_twap_frame(
            bad_e18, recv_ts=V2_TIME, normalized_ts=V2_TIME, recv_monotonic_ns=13
        )


def test_f17_polybolt_close_codes_and_control_frames() -> None:
    d_auth = polybolt_reconnect_decision(POLYBOLT_CLOSE_AUTH_FAILED)
    assert d_auth.should_reconnect is False and d_auth.fatal is True

    d_policy = polybolt_reconnect_decision(POLYBOLT_CLOSE_POLICY_BREACH)
    assert d_policy.should_reconnect is False and d_policy.fatal is True

    d_drain = polybolt_reconnect_decision(POLYBOLT_CLOSE_DRAINING, jitter_ratio=0.5)
    assert d_drain.should_reconnect is True and d_drain.delay_seconds == 5.0

    d_slow = polybolt_reconnect_decision(POLYBOLT_CLOSE_SLOW_CONSUMER, attempt=2, jitter_ratio=0.5)
    assert d_slow.should_reconnect is True and d_slow.delay_seconds > 1.0

    d_unavail = polybolt_reconnect_decision(
        None, error_code="auth_unavailable", attempt=1, jitter_ratio=0.0
    )
    assert d_unavail.should_reconnect is True and d_unavail.fresh_connection is True

    ctrl = parse_polybolt_control_frame(
        {"op": "error", "code": "auth_invalid", "message": "bad key"}
    )
    assert ctrl is not None and ctrl.fatal is True


def test_f17_collector_polybolt_mode_auth_fatal_and_distinct_live_readiness(
    tmp_path: Path,
) -> None:
    clock = _FixedClock(V2_TIME)

    class _FatalAuthRunner:
        async def stream_twap_messages(
            self,
            assets: Sequence[Asset],
            *,
            stop_event: asyncio.Event,
            window_seconds: int = 60,
        ) -> AsyncIterator[Mapping[str, object]]:
            raise PolyBoltConnectionError("bad creds", close_code=4001, error_code="auth_invalid")
            yield {}  # pragma: no cover

    transport = PublicTransport()
    collector = ChainlinkTwapCollector(
        transport,
        clock,
        assets=(Asset.SOL,),
        provider_mode="polybolt",
        polybolt_runner=_FatalAuthRunner(),  # type: ignore[arg-type]
    )
    stop = asyncio.Event()
    asyncio.run(collector.run(stop))
    status = collector.status()
    assert status.provider_mode == "polybolt"
    assert status.endpoint_url == POLYBOLT_WS_URL
    assert status.selected_topic == POLYBOLT_CHANNEL_TWAP
    assert status.auth_fatal is True
    assert status.subscription_status == "AUTH_FATAL"
    assert (
        collector.live_stream_ready(Asset.SOL, now=V2_TIME, max_age=timedelta(seconds=30))
        is False
    )

    # Verify OfficialPriceToBeatService reports CHAINLINK_AUTH_FATAL and never substitutes proxy
    repo = SQLitePriceToBeatRepository(tmp_path / "ptb.sqlite3")
    repo.initialize()
    service = OfficialPriceToBeatService(
        repository=repo,
        chainlink=collector,
        binance_hourly=BinanceHourlyOfficialCollector(transport, clock),
        policy=ReferenceFreshnessPolicy(
            max_source_age=timedelta(seconds=30),
            max_receive_latency=timedelta(seconds=30),
            boundary_tolerance=timedelta(seconds=15),
        ),
    )
    market = Market(
        market_id="m-sol-5m",
        condition_id="cond-sol-5m",
        asset=Asset.SOL,
        horizon=Horizon.FIVE_MINUTES,
        window_start=V2_TIME,
        window_end=V2_TIME + timedelta(minutes=5),
        tokens=(
            MarketToken("tok-up", OutcomeSide.UP),
            MarketToken("tok-down", OutcomeSide.DOWN),
        ),
        settlement_source="https://data.chain.link/streams/sol-usd",
    )
    discovery = MarketDiscovery(
        event_id="ev-1",
        slug="sol-5m",
        question="SOL up?",
        market=market,
        settlement=SettlementMetadata(
            market_id=market.market_id,
            condition_id=market.condition_id,
            resolution_source=market.settlement_source,
            rules="Chainlink 60s TWAP",
            method=SettlementMethod.CHAINLINK_TWAP,
            configuration_id="cfg-1",
            asset=Asset.SOL,
            horizon=Horizon.FIVE_MINUTES,
            reference_period_seconds=60,
            version="v1",
            lineage=EventLineage(DataSource.POLYMARKET_GAMMA, V2_TIME, V2_TIME, V2_TIME, 1),
        ),
    )
    res = asyncio.run(service.resolve(discovery, observed_at=V2_TIME))
    assert res.ready is False
    assert res.reason == "CHAINLINK_AUTH_FATAL"
    assert service.live_stream_ready(Asset.SOL, observed_at=V2_TIME) is False
    assert service.latest_official_reference(discovery, observed_at=V2_TIME) is None
