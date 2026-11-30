"""Audit remediation regression tests for Wave 1: Data Accuracy (F01, F09, F13, F14, F15, F16)."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from direction_engine_v3.adapters.binance import parse_aggregate_trade, parse_depth_delta
from direction_engine_v3.adapters.chainlink.rtds import parse_twap
from direction_engine_v3.domain import (
    Asset,
    Horizon,
    Market,
    MarketToken,
    OutcomeSide,
    ProxyReference,
)
from direction_engine_v3.features import (
    DIRECTIONAL_FEATURE_SCHEMA_V2,
    ExternalTemporalState,
    build_directional_features,
)
from direction_engine_v3.market_data import (
    OFFICIAL_REFERENCE_SOURCES,
    MarketBucket,
    MarketDiscovery,
    ReferenceFreshnessPolicy,
    SQLitePriceToBeatRepository,
    establish_price_to_beat,
    official_reference_from_chainlink_twap,
)
from direction_engine_v3.market_data.binance_runtime import (
    BinanceExternalCollector,
    BinanceLocalOrderBook,
)
from direction_engine_v3.market_data.contracts import (
    CryptoTopOfBook,
    DataSource,
    EventLineage,
    SettlementMetadata,
    SettlementMethod,
)
from direction_engine_v3.market_data.official_runtime import (
    BinanceHourlyOfficialCollector,
    ChainlinkTwapCollector,
    OfficialPriceToBeatService,
)
from direction_engine_v3.settlement.official import (
    DirectionalCheckpointLabeler,
    OfficialSettlementResult,
    OfficialSettlementStatus,
)
from direction_engine_v3.storage import (
    SQLiteDirectionalCorpusRepository,
    SQLitePaperRepository,
)
from direction_engine_v3.storage.directional_corpus import (
    REQUIRED_SIGNAL_FEATURES,
)

NOW = datetime(2026, 11, 28, 12, 0, 0, tzinfo=UTC)


def _settlement_meta(market: Market, source_url: str) -> SettlementMetadata:
    return SettlementMetadata(
        market_id=market.market_id,
        condition_id=market.condition_id,
        resolution_source=source_url,
        rules="Official Chainlink 60s TWAP",
        method=SettlementMethod.CHAINLINK_TWAP,
        configuration_id=None,
        asset=market.asset,
        horizon=market.horizon,
        reference_period_seconds=60,
        version="v1",
        lineage=EventLineage(DataSource.POLYMARKET_GAMMA, NOW, NOW, NOW, 1),
    )


class _Clock:
    def __init__(self, now: datetime = NOW) -> None:
        self.now = now
        self._mono = 1_000_000

    def utc_now(self) -> datetime:
        return self.now

    def monotonic_ns(self) -> int:
        self._mono += 1000
        return self._mono


class _NullTransport:
    async def get_json(self, url: str, *, params: dict[str, str] | None = None) -> object:
        raise AssertionError(f"unexpected get_json {url} {params}")


# ---------------------------------------------------------------------------
# F01: Binance diff-depth local order book, deletions, one-sided, gaps, resync
# ---------------------------------------------------------------------------


def test_f01_binance_diff_depth_local_book_handles_deep_delta_deletion_one_sided_and_gap() -> None:
    clock: Any = _Clock(NOW)
    feature_state = ExternalTemporalState(max_age=timedelta(seconds=180), minimum_points=2)
    collector = BinanceExternalCollector(
        _NullTransport(),  # type: ignore[arg-type]
        clock,
        feature_state=feature_state,
        assets=(Asset.BTC,),
    )

    # 1. Unsynchronized delta is buffered and NEVER treated as best bid/ask
    unsynced = collector.ingest_ws_spot_depth(
        Asset.BTC,
        {
            "e": "depthUpdate",
            "E": int(NOW.timestamp() * 1000),
            "s": "BTCUSDT",
            "U": 99,
            "u": 100,
            "b": [["90000.00", "1.0"]],
            "a": [["95000.00", "1.0"]],
        },
    )
    assert unsynced is None
    assert collector.local_book(Asset.BTC).state == "UNSYNCHRONIZED"

    # 2. Bootstrap via REST snapshot (lastUpdateId=100 -> drops buffered u<=100)
    top, l5 = collector.apply_rest_depth_snapshot(
        Asset.BTC,
        {
            "lastUpdateId": 100,
            "bids": [["92000.00", "3.0"], ["91990.00", "2.0"]],
            "asks": [["92010.00", "1.0"], ["92020.00", "4.0"]],
        },
        recv_ts=NOW,
    )
    assert top is not None
    assert top.bid_price == Decimal("92000.00")
    assert top.ask_price == Decimal("92010.00")
    assert top.lineage.source_ts is None  # REST depth has no exchange timestamp
    assert l5 == Decimal("0")  # (3+2 - (1+4)) / 10 = 0

    # 3. Deep level delta (90000 / 95000) must NOT corrupt best bid/ask!
    t1 = NOW + timedelta(seconds=1)
    clock.now = t1
    after_deep = collector.ingest_ws_spot_depth(
        Asset.BTC,
        {
            "e": "depthUpdate",
            "E": int(t1.timestamp() * 1000),
            "s": "BTCUSDT",
            "U": 101,
            "u": 101,
            "b": [["90000.00", "5.0"]],
            "a": [["95000.00", "5.0"]],
        },
    )
    assert after_deep is not None
    assert after_deep.bid_price == Decimal("92000.00")
    assert after_deep.ask_price == Decimal("92010.00")

    # 4. One-sided update + qty==0 deletion of best bid promotes second-best bid cleanly
    t2 = NOW + timedelta(seconds=2)
    clock.now = t2
    after_delete = collector.ingest_ws_spot_depth(
        Asset.BTC,
        {
            "e": "depthUpdate",
            "E": int(t2.timestamp() * 1000),
            "s": "BTCUSDT",
            "U": 102,
            "u": 102,
            "b": [["92000.00", "0"]],
            "a": [],
        },
    )
    assert after_delete is not None
    assert after_delete.bid_price == Decimal("91990.00")
    assert after_delete.ask_price == Decimal("92010.00")

    # 5. Sequence gap (u=102 -> U=105) invalidates local book and triggers RESYNC_REQUIRED
    t3 = NOW + timedelta(seconds=3)
    clock.now = t3
    after_gap = collector.ingest_ws_spot_depth(
        Asset.BTC,
        {
            "e": "depthUpdate",
            "E": int(t3.timestamp() * 1000),
            "s": "BTCUSDT",
            "U": 105,
            "u": 106,
            "b": [["91995.00", "1.0"]],
            "a": [],
        },
    )
    assert after_gap is None
    assert collector.local_book(Asset.BTC).state == "RESYNC_REQUIRED"
    assert collector.local_book(Asset.BTC).sequence_gaps == 1

    # 6. Fresh REST resync snapshot replays buffered delta (105..106) cleanly
    resynced, _ = collector.apply_rest_depth_snapshot(
        Asset.BTC,
        {
            "lastUpdateId": 105,
            "bids": [["91990.00", "2.0"]],
            "asks": [["92010.00", "1.0"]],
        },
        recv_ts=t3,
    )
    assert resynced is not None
    assert resynced.bid_price == Decimal("91995.00")
    assert resynced.update_id == 106
    assert collector.local_book(Asset.BTC).is_synchronized


def test_f01_local_order_book_reset_invalidates_until_resync() -> None:
    book = BinanceLocalOrderBook(Asset.ETH)
    delta = parse_depth_delta(
        {
            "e": "depthUpdate",
            "E": int(NOW.timestamp() * 1000),
            "s": "ETHUSDT",
            "U": 10,
            "u": 10,
            "b": [["3000.00", "1.0"]],
            "a": [],
        },
        asset=Asset.ETH,
        recv_ts=NOW,
        normalized_ts=NOW,
        recv_monotonic_ns=1,
    )
    assert book.apply_delta(delta) == (None, None)
    book.reset(count_resync=True)
    assert book.needs_resync is True
    assert book.resync_count == 1


# ---------------------------------------------------------------------------
# F09 + F14: No future history leakage & true elapsed-span warm-up
# ---------------------------------------------------------------------------


def _seed_point(
    state: ExternalTemporalState,
    *,
    asset: Asset,
    idx: int,
    px: Decimal,
    source_ts: datetime,
    recv_ts: datetime | None = None,
) -> ProxyReference:
    r_ts = recv_ts or source_ts
    lin = EventLineage(DataSource.BINANCE_SPOT, source_ts, r_ts, r_ts, idx + 1)
    ref = ProxyReference(
        reference_id=f"r-{asset.value}-{idx}",
        market_id="m1",
        asset=asset,
        value=px,
        source="BINANCE_SPOT_WS",
        source_ts=source_ts,
        recv_ts=r_ts,
        effective_ts=source_ts,
    )
    state.add_reference(ref)
    state.add_book(
        CryptoTopOfBook(
            asset=asset,
            bid_price=px - Decimal("0.1"),
            bid_quantity=Decimal("2"),
            ask_price=px + Decimal("0.1"),
            ask_quantity=Decimal("1"),
            update_id=idx + 1,
            lineage=lin,
        ),
        book_imbalance_l5=Decimal("0.25"),
    )
    state.add_trade(
        parse_aggregate_trade(
            {
                "e": "aggTrade",
                "E": int(source_ts.timestamp() * 1000),
                "s": f"{asset.value}USDT",
                "a": idx + 1,
                "p": str(px),
                "q": "1.5",
                "m": False,
            },
            asset=asset,
            recv_ts=r_ts,
            normalized_ts=r_ts,
            recv_monotonic_ns=idx + 1,
        )
    )
    return ref


def test_f14_0_2s_history_is_not_ready_and_short_history_does_not_fabricate_10s_30s_60s() -> None:
    state = ExternalTemporalState(max_age=timedelta(seconds=180), minimum_points=3)
    for i, px in enumerate((Decimal("100"), Decimal("100.5"), Decimal("101"))):
        _seed_point(
            state,
            asset=Asset.BTC,
            idx=i,
            px=px,
            source_ts=NOW + timedelta(milliseconds=100 * i),
        )
    obs = NOW + timedelta(milliseconds=200)
    cur = ProxyReference("cur", "m1", Asset.BTC, Decimal("101"), "BINANCE_SPOT_WS", obs, obs, obs)
    # 0.2s span MUST fail warm-up!
    res = state.build_snapshot(asset=Asset.BTC, current_reference=cur, observed_at=obs)
    assert res.reason == "FEATURE_HISTORY_WARMING"
    assert res.snapshot is None

    # With 15s span: ready, return_10s and vol_10s populated, but 30s and 60s MUST be None!
    state2 = ExternalTemporalState(
        max_age=timedelta(seconds=180),
        minimum_points=3,
        minimum_span=timedelta(seconds=10),
    )
    for i, (sec, px) in enumerate(((0, "100"), (5, "101"), (15, "102"))):
        _seed_point(
            state2,
            asset=Asset.BTC,
            idx=i,
            px=Decimal(px),
            source_ts=NOW + timedelta(seconds=sec),
        )
    obs15 = NOW + timedelta(seconds=15)
    cur15 = ProxyReference(
        "cur15", "m1", Asset.BTC, Decimal("102"), "BINANCE_SPOT_WS", obs15, obs15, obs15
    )
    res15 = state2.build_snapshot(asset=Asset.BTC, current_reference=cur15, observed_at=obs15)
    assert res15.reason == "FEATURES_READY"
    assert res15.snapshot is not None
    assert res15.snapshot.return_10s is not None
    assert res15.snapshot.realized_vol_per_sqrt_sec is not None
    assert res15.snapshot.return_30s is None
    assert res15.snapshot.return_60s is None


def test_f09_future_source_and_recv_entries_are_excluded_and_component_timestamps_match() -> None:
    state = ExternalTemporalState(
        max_age=timedelta(seconds=180),
        minimum_points=3,
        minimum_span=timedelta(seconds=10),
    )
    for i, (sec, px) in enumerate(((0, "100"), (5, "101"), (15, "102"))):
        _seed_point(
            state,
            asset=Asset.BTC,
            idx=i,
            px=Decimal(px),
            source_ts=NOW + timedelta(seconds=sec),
        )
    obs = NOW + timedelta(seconds=15)
    cur = ProxyReference("cur", "m1", Asset.BTC, Decimal("102"), "BINANCE_SPOT_WS", obs, obs, obs)
    clean = state.build_snapshot(asset=Asset.BTC, current_reference=cur, observed_at=obs)
    assert clean.snapshot is not None
    baseline_ret10 = clean.snapshot.return_10s

    # Inject a future source_ts (+25s) AND a future recv_ts (source<=obs, recv>obs)
    fut_ts = obs + timedelta(seconds=10)
    state.add_reference(
        ProxyReference(
            "fut-src", "m1", Asset.BTC, Decimal("250"), "BINANCE_SPOT_WS", fut_ts, fut_ts, fut_ts
        )
    )
    state.add_reference(
        ProxyReference(
            "fut-recv", "m1", Asset.BTC, Decimal("300"), "BINANCE_SPOT_WS", obs, fut_ts, obs
        )
    )
    state.add_perpetual_price(Asset.BTC, Decimal("999"), source_ts=obs, recv_ts=fut_ts)

    after = state.build_snapshot(asset=Asset.BTC, current_reference=cur, observed_at=obs)
    assert after.reason == "FEATURES_READY"
    assert after.snapshot is not None
    # Neither future reference nor future-received perp leaks into features!
    assert after.snapshot.return_10s == baseline_ret10
    assert after.snapshot.real_spot_perp_basis is None
    assert after.snapshot.source_ts <= obs
    excluded = after.diagnostics["future_entries_excluded"]
    assert isinstance(excluded, dict)
    assert excluded["references"] == 2

    # Verify per-component feature source_ts is preserved in build_directional_features
    perp_ts = NOW + timedelta(seconds=5)
    state.add_perpetual_price(Asset.BTC, Decimal("102.5"), source_ts=perp_ts, recv_ts=perp_ts)
    with_perp = state.build_snapshot(asset=Asset.BTC, current_reference=cur, observed_at=obs)
    assert with_perp.snapshot is not None
    market = Market(
        "m1",
        "c1",
        Asset.BTC,
        Horizon.FIVE_MINUTES,
        (MarketToken("up", OutcomeSide.UP), MarketToken("down", OutcomeSide.DOWN)),
        NOW,
        NOW + timedelta(minutes=5),
        OFFICIAL_REFERENCE_SOURCES[MarketBucket(Asset.BTC, Horizon.FIVE_MINUTES)],
    )
    source_url = OFFICIAL_REFERENCE_SOURCES[MarketBucket(Asset.BTC, Horizon.FIVE_MINUTES)]
    discovery = MarketDiscovery(
        event_id="ev-1",
        slug="btc-updown-5m",
        question="BTC 5m",
        market=market,
        settlement=_settlement_meta(market, source_url),
    )
    ptb_twap = parse_twap(
        {
            "topic": "crypto_prices_twap_sixty",
            "type": "update",
            "timestamp": int(NOW.timestamp() * 1000),
            "payload": {
                "symbol": "btc/usd",
                "window_s": 60,
                "full_accuracy_value": "100000000000000000000",
                "value": "100",
                "timestamp": int(NOW.timestamp() * 1000),
            },
        },
        asset=Asset.BTC,
        window_seconds=60,
        recv_ts=NOW,
        normalized_ts=NOW,
        recv_monotonic_ns=1,
    )
    ptb_ref = official_reference_from_chainlink_twap(
        market, ptb_twap, recv_ts=NOW, normalized_ts=NOW, is_price_to_beat=True
    )
    ptb = establish_price_to_beat(
        discovery,
        ptb_ref,
        observed_at=NOW,
        persistence_id="ptb-1",
        policy=ReferenceFreshnessPolicy(
            timedelta(seconds=30), timedelta(seconds=5), timedelta(seconds=15)
        ),
    )
    fv = build_directional_features(
        market,
        ptb,
        with_perp.snapshot,
        generated_at=obs,
        feature_set_version=DIRECTIONAL_FEATURE_SCHEMA_V2,
    )
    by_name = {item.name: item for item in fv.features}
    assert "real_spot_perp_basis" in by_name
    for item in fv.features:
        assert item.source_ts <= obs


# ---------------------------------------------------------------------------
# F13: Official reference keeps payload source_ts separate from publisher_ts
# ---------------------------------------------------------------------------


def test_f13_stale_chainlink_payload_not_masked_by_fresh_publisher_ts(tmp_path: Path) -> None:
    clock = _Clock(NOW)
    collector = ChainlinkTwapCollector(_NullTransport(), clock)  # type: ignore[arg-type]
    stale_payload_ts = NOW - timedelta(seconds=180)
    collector.handle_message(
        {
            "topic": "crypto_prices_twap_sixty",
            "type": "update",
            "timestamp": int(NOW.timestamp() * 1000),  # Fresh RTDS wrapper timestamp
            "payload": {
                "symbol": "btc/usd",
                "window_s": 60,
                "full_accuracy_value": "60000000000000000000000",
                "value": "60000",
                "timestamp": int(stale_payload_ts.timestamp() * 1000),  # Stale payload!
            },
        }
    )
    # 1. Collector status tracks source_ts and publisher_ts separately
    status = collector.status()
    assert status.per_asset["BTC"]["last_source_timestamp"] == stale_payload_ts.isoformat()
    assert status.per_asset["BTC"]["last_publisher_timestamp"] == NOW.isoformat()

    # 2. OfficialPriceToBeatService MUST reject stale payload for both PTB and live ref
    repo = SQLitePriceToBeatRepository(tmp_path / "ptb.sqlite3")
    repo.initialize()
    service = OfficialPriceToBeatService(
        repository=repo,
        chainlink=collector,
        binance_hourly=BinanceHourlyOfficialCollector(_NullTransport(), clock),  # type: ignore[arg-type]
        policy=ReferenceFreshnessPolicy(
            max_source_age=timedelta(seconds=120),
            max_receive_latency=timedelta(seconds=30),
            boundary_tolerance=timedelta(seconds=90),
        ),
    )
    source_url = OFFICIAL_REFERENCE_SOURCES[MarketBucket(Asset.BTC, Horizon.FIVE_MINUTES)]
    market = Market(
        "m-btc-5m",
        "c-btc-5m",
        Asset.BTC,
        Horizon.FIVE_MINUTES,
        (MarketToken("up", OutcomeSide.UP), MarketToken("down", OutcomeSide.DOWN)),
        NOW,
        NOW + timedelta(minutes=5),
        source_url,
    )
    discovery = MarketDiscovery(
        event_id="ev-btc",
        slug="btc-updown-5m",
        question="BTC 5m",
        market=market,
        settlement=_settlement_meta(market, source_url),
    )
    assert service.latest_official_reference(discovery, observed_at=NOW) is None
    res = asyncio.run(service.resolve(discovery, observed_at=NOW))
    assert res.ptb_status == "PTB_UNAVAILABLE"

    # 3. 5m PTB also rejects a sample 45s away from market open even if global tolerance is 90s
    off_boundary_ts = NOW + timedelta(seconds=45)
    clock.now = off_boundary_ts
    collector.handle_message(
        {
            "topic": "crypto_prices_twap_sixty",
            "type": "update",
            "timestamp": int(off_boundary_ts.timestamp() * 1000),
            "payload": {
                "symbol": "btc/usd",
                "window_s": 60,
                "full_accuracy_value": "60500000000000000000000",
                "value": "60500",
                "timestamp": int(off_boundary_ts.timestamp() * 1000),
            },
        }
    )
    res_off = asyncio.run(service.resolve(discovery, observed_at=off_boundary_ts))
    assert res_off.ptb_status == "PTB_UNAVAILABLE"


# ---------------------------------------------------------------------------
# F15: Label queue prevents head-of-line blocking with backoff & quarantine
# ---------------------------------------------------------------------------


class _SelectiveResolver:
    def __init__(self, valid_conditions: set[str], void_conditions: set[str]) -> None:
        self._valid = valid_conditions
        self._void = void_conditions

    async def resolve(
        self,
        *,
        condition_id: str,
        asset: Asset,
        horizon: Horizon,
        expected_market_id: str,
    ) -> OfficialSettlementResult:
        if condition_id in self._void:
            return OfficialSettlementResult(
                status=OfficialSettlementStatus.VOID,
                market_id=expected_market_id,
                condition_id=condition_id,
                asset=asset,
                horizon=horizon,
                winning_side=None,
                settlement_source_kind="OFFICIAL",
                source="POLYMARKET_OFFICIAL_METADATA",
                resolved_at=NOW,
                observed_at=NOW,
                evidence_hash=f"hash-{condition_id}",
                reason="VOID_MARKET",
                evidence={},
            )
        if condition_id in self._valid:
            return OfficialSettlementResult(
                status=OfficialSettlementStatus.SETTLED,
                market_id=expected_market_id,
                condition_id=condition_id,
                asset=asset,
                horizon=horizon,
                winning_side=OutcomeSide.UP,
                settlement_source_kind="OFFICIAL",
                source="POLYMARKET_OFFICIAL_METADATA",
                resolved_at=NOW - timedelta(minutes=1),
                observed_at=NOW,
                evidence_hash=f"hash-{condition_id}",
                reason="OFFICIAL_WINNING_OUTCOME",
                evidence={},
            )
        raise RuntimeError("upstream stuck condition")


def test_f15_stuck_old_conditions_do_not_head_of_line_block_new_valid_conditions(
    tmp_path: Path,
) -> None:
    paper = SQLitePaperRepository(tmp_path / "paper.sqlite3")
    paper.initialize()
    corpus = SQLiteDirectionalCorpusRepository(tmp_path / "corpus.sqlite3")
    corpus.initialize()

    # Create 3 old stuck conditions (2 failing + 1 VOID) and 1 newer valid condition.
    for i, cid in enumerate(("stuck-1", "stuck-2", "void-1", "valid-new")):
        obs = NOW - timedelta(minutes=30 - i)
        corpus.save_checkpoint_observation(
            checkpoint_id=f"cp-{cid}",
            asset=Asset.BTC,
            horizon=Horizon.FIVE_MINUTES,
            condition_id=cid,
            checkpoint_target_tte_seconds=60,
            feature_schema_version="v3.15.3-directional-official-ptb",
            observed_at=obs,
            actual_tte_seconds=60,
            payload={
                "market_id": f"m-{cid}",
                "window_start": (obs - timedelta(minutes=4)).isoformat(),
                "window_end": (obs + timedelta(minutes=1)).isoformat(),
            },
        )

    clock = _Clock(NOW)
    labeler = DirectionalCheckpointLabeler(
        paper_repository=paper,
        corpus_repository=corpus,
        resolver=_SelectiveResolver({"valid-new"}, {"void-1"}),  # type: ignore[arg-type]
        clock=clock,
        max_conditions_per_pass=2,
    )

    # Pass 1 hits stuck-1 and stuck-2 -> puts both into backoff
    r1 = asyncio.run(labeler.run_once())
    assert r1["corpus_label_conditions_blocked"] == 2
    assert r1["corpus_label_conditions_resolved"] == 0

    # Pass 2: stuck-1 & stuck-2 are in backoff -> void-1 (terminal) + valid-new (LABELED)
    clock.now = NOW + timedelta(seconds=30)
    r2 = asyncio.run(labeler.run_once())
    assert r2["corpus_label_conditions_terminal"] == 1
    assert r2["corpus_label_conditions_resolved"] == 1
    assert r2["corpus_label_rows_attached"] == 1

    # Verify VOID condition is marked TERMINAL_VOID and never re-selected
    tasks = paper.latest_corpus_label_tasks_by_condition()
    assert tasks["void-1"].state == "TERMINAL_VOID"
    assert tasks["valid-new"].state == "LABELED"


# ---------------------------------------------------------------------------
# F16: TRAINING_READY rejects empty or missing-required-feature rows
# ---------------------------------------------------------------------------


def test_f16_training_ready_rejects_empty_and_incomplete_required_features(tmp_path: Path) -> None:
    # Case 1: Empty feature_vector -> NEVER TRAINING_READY
    empty_corpus = SQLiteDirectionalCorpusRepository(tmp_path / "empty.sqlite3")
    empty_corpus.initialize()
    for i in range(100):
        cid = f"c-empty-{i}"
        obs = NOW - timedelta(hours=2) + timedelta(seconds=i)
        for target in (120, 90, 60, 45):
            empty_corpus.save_checkpoint_observation(
                checkpoint_id=f"{cid}-{target}",
                asset=Asset.BTC,
                horizon=Horizon.FIVE_MINUTES,
                condition_id=cid,
                checkpoint_target_tte_seconds=target,
                feature_schema_version="v3.15.3-directional-official-ptb",
                observed_at=obs + timedelta(milliseconds=target),
                actual_tte_seconds=target,
                payload={"window_end": (obs + timedelta(minutes=1)).isoformat()},
            )
        empty_corpus.attach_verified_outcome_to_condition_once(
            condition_id=cid,
            official_resolved_at=obs + timedelta(minutes=2),
            attached_at=obs + timedelta(minutes=3),
            outcome={
                "settlement_source_kind": "OFFICIAL",
                "outcome_up": i % 2 == 0,
                "winning_side": "UP" if i % 2 == 0 else "DOWN",
            },
        )
    rep_empty = empty_corpus.training_readiness_report(now=NOW)
    btc_empty = next(
        b for b in rep_empty["buckets"] if b["asset"] == "BTC" and b["horizon"] == "5m"
    )
    assert btc_empty["readiness_state"] == "FEATURE_COMPLETENESS_FAILED"
    assert "FEATURE_COMPLETENESS_FAILED" in btc_empty["all_failed_gates"]

    # Case 2: Only 2 features present (missing 12 of 13 required features) -> NEVER TRAINING_READY
    partial_corpus = SQLiteDirectionalCorpusRepository(tmp_path / "partial.sqlite3")
    partial_corpus.initialize()
    for i in range(100):
        cid = f"c-partial-{i}"
        obs = NOW - timedelta(hours=2) + timedelta(seconds=i)
        for target in (120, 90, 60, 45):
            partial_corpus.save_checkpoint_observation(
                checkpoint_id=f"{cid}-{target}",
                asset=Asset.BTC,
                horizon=Horizon.FIVE_MINUTES,
                condition_id=cid,
                checkpoint_target_tte_seconds=target,
                feature_schema_version="v3.15.3-directional-official-ptb",
                observed_at=obs + timedelta(milliseconds=target),
                actual_tte_seconds=target,
                payload={
                    "window_end": (obs + timedelta(minutes=1)).isoformat(),
                    "feature_vector": {
                        "feature_set_version": "v3.15.3-directional-official-ptb",
                        "generated_at": obs.isoformat(),
                        "features": [
                            {
                                "name": "short_return",
                                "value": str(i + 1),
                                "source_ts": obs.isoformat(),
                            },
                            {
                                "name": "spot_perp_basis",
                                "value": "0",
                                "source_ts": obs.isoformat(),
                            },
                        ],
                    },
                },
            )
        partial_corpus.attach_verified_outcome_to_condition_once(
            condition_id=cid,
            official_resolved_at=obs + timedelta(minutes=2),
            attached_at=obs + timedelta(minutes=3),
            outcome={
                "settlement_source_kind": "OFFICIAL",
                "outcome_up": i % 2 == 0,
                "winning_side": "UP" if i % 2 == 0 else "DOWN",
            },
        )
    rep_partial = partial_corpus.training_readiness_report(now=NOW)
    btc_partial = next(
        b for b in rep_partial["buckets"] if b["asset"] == "BTC" and b["horizon"] == "5m"
    )
    assert btc_partial["readiness_state"] == "FEATURE_COMPLETENESS_FAILED"
    assert len(btc_partial["missing_required_features"]) == len(REQUIRED_SIGNAL_FEATURES) - 1
