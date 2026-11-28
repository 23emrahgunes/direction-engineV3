"""Asset-level Binance Spot/Perpetual public collector for 5m directional features.

Uses only allowlisted read-only public Binance endpoints (WebSocket streams with
single-per-asset REST fallback). Never uses credentials, never submits orders,
and never converts proxy quotes into OfficialReference.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Final

from direction_engine_v3.adapters.binance import (
    parse_aggregate_trade,
    parse_depth_top,
    parse_rest_aggregate_trade,
    stream_url,
)
from direction_engine_v3.adapters.public_transport import PublicTransport
from direction_engine_v3.domain import Asset, ProxyReference
from direction_engine_v3.domain._validation import require_utc
from direction_engine_v3.features.temporal import ExternalTemporalState
from direction_engine_v3.market_data.clock import SystemClock
from direction_engine_v3.market_data.contracts import (
    CryptoTopOfBook,
    CryptoTrade,
    DataSource,
    EventLineage,
)
from direction_engine_v3.market_data.errors import MarketDataSchemaError
from direction_engine_v3.market_data.retry import RetryPolicy

BINANCE_SPOT_DEPTH_URL: Final = "https://api.binance.com/api/v3/depth"
BINANCE_SPOT_AGG_TRADES_URL: Final = "https://api.binance.com/api/v3/aggTrades"
DEFAULT_REST_TRADE_LIMIT: Final = 100
DEFAULT_REST_DEPTH_LIMIT: Final = 5
_ZERO = Decimal("0")
_TWO = Decimal("2")


@dataclass(frozen=True, slots=True)
class BinanceAssetSnapshot:
    """Single per-asset snapshot shared across all horizons (5m/15m/1h) in one cycle."""

    asset: Asset
    top_of_book: CryptoTopOfBook | None
    book_imbalance_l5: Decimal | None
    trades: tuple[CryptoTrade, ...]
    perpetual_price: Decimal | None
    perpetual_source_ts: datetime | None
    source_mode: str
    observed_at: datetime
    error: str | None = None

    def proxy_reference_for_market(self, market_id: str) -> ProxyReference | None:
        if self.top_of_book is None:
            return None
        mid = (self.top_of_book.bid_price + self.top_of_book.ask_price) / _TWO
        source_ts = self.top_of_book.lineage.source_ts or self.top_of_book.lineage.recv_ts
        return ProxyReference(
            reference_id=(
                f"proxy:{market_id}:binance:{self.asset.value}:{self.top_of_book.update_id}"
            ),
            market_id=market_id,
            asset=self.asset,
            value=mid,
            source=f"BINANCE_SPOT_{self.source_mode}",
            source_ts=source_ts,
            recv_ts=self.top_of_book.lineage.recv_ts,
            effective_ts=source_ts,
        )


@dataclass(slots=True)
class _AssetStreamMetrics:
    spot_trade_messages: int = 0
    spot_depth_messages: int = 0
    perp_trade_messages: int = 0
    parse_errors: int = 0
    rest_fallbacks: int = 0
    last_spot_ts: datetime | None = None
    last_perp_ts: datetime | None = None
    last_perp_price: Decimal | None = None
    last_l5_imbalance: Decimal | None = None
    last_error: str | None = None


class BinanceExternalCollector:
    """Per-asset public Binance Spot/Perp collector feeding ExternalTemporalState."""

    def __init__(
        self,
        transport: PublicTransport,
        clock: SystemClock,
        *,
        feature_state: ExternalTemporalState,
        diagnostic_feature_state: ExternalTemporalState | None = None,
        assets: Sequence[Asset] = tuple(Asset),
        retry_policy: RetryPolicy | None = None,
        rest_trade_limit: int = DEFAULT_REST_TRADE_LIMIT,
    ) -> None:
        if rest_trade_limit < 1:
            raise ValueError("rest_trade_limit must be positive")
        self._transport = transport
        self._clock = clock
        self._feature_state = feature_state
        self._diagnostic_feature_state = diagnostic_feature_state
        self._assets = tuple(assets)
        if not self._assets or len(set(self._assets)) != len(self._assets):
            raise ValueError("assets must be a non-empty unique sequence")
        self._retry_policy = retry_policy or RetryPolicy(max_attempts=8)
        self._rest_trade_limit = rest_trade_limit
        self._metrics: dict[Asset, _AssetStreamMetrics] = {
            asset: _AssetStreamMetrics() for asset in self._assets
        }

    async def run(self, stop_event: asyncio.Event) -> None:
        """Maintain read-only Spot + Perpetual public WebSocket streams per asset."""

        tasks: list[asyncio.Task[None]] = []
        for asset in self._assets:
            tasks.append(asyncio.create_task(self._run_spot_trades(asset, stop_event)))
            tasks.append(asyncio.create_task(self._run_spot_depth(asset, stop_event)))
            tasks.append(asyncio.create_task(self._run_perp_trades(asset, stop_event)))
        try:
            await stop_event.wait()
        finally:
            for task in tasks:
                task.cancel()
            for task in tasks:
                with suppress(asyncio.CancelledError):
                    await task

    async def collect_asset_snapshot(
        self,
        asset: Asset,
        *,
        now: datetime,
        max_ws_age: timedelta = timedelta(seconds=15),
    ) -> BinanceAssetSnapshot:
        """Return a fresh per-asset snapshot (preferring WS; single REST fallback if stale)."""

        require_utc("now", now)
        metrics = self._metrics[asset]
        latest_book = self._feature_state.latest_book(asset)
        if latest_book is not None:
            book_ts = latest_book.lineage.source_ts or latest_book.lineage.recv_ts
            if timedelta(0) <= now - book_ts <= max_ws_age:
                return BinanceAssetSnapshot(
                    asset=asset,
                    top_of_book=latest_book,
                    book_imbalance_l5=metrics.last_l5_imbalance,
                    trades=(),
                    perpetual_price=metrics.last_perp_price,
                    perpetual_source_ts=metrics.last_perp_ts,
                    source_mode="WS",
                    observed_at=now,
                )
        return await self.fetch_asset_rest_snapshot(asset, now=now)

    async def collect_all_assets(
        self,
        *,
        now: datetime,
        max_ws_age: timedelta = timedelta(seconds=15),
    ) -> dict[Asset, BinanceAssetSnapshot]:
        """Collect one clean snapshot per asset (shared by 5m, 15m, and 1h buckets)."""

        results = await asyncio.gather(
            *(
                self.collect_asset_snapshot(asset, now=now, max_ws_age=max_ws_age)
                for asset in self._assets
            ),
            return_exceptions=True,
        )
        snapshots: dict[Asset, BinanceAssetSnapshot] = {}
        for asset, result in zip(self._assets, results, strict=True):
            if isinstance(result, Exception):
                self._metrics[asset].last_error = f"{type(result).__name__}: {result}"[:240]
                snapshots[asset] = BinanceAssetSnapshot(
                    asset=asset,
                    top_of_book=None,
                    book_imbalance_l5=None,
                    trades=(),
                    perpetual_price=self._metrics[asset].last_perp_price,
                    perpetual_source_ts=self._metrics[asset].last_perp_ts,
                    source_mode="REST_FAILED",
                    observed_at=now,
                    error=type(result).__name__,
                )
            elif isinstance(result, BinanceAssetSnapshot):
                snapshots[asset] = result
        return snapshots

    async def fetch_asset_rest_snapshot(
        self,
        asset: Asset,
        *,
        now: datetime,
    ) -> BinanceAssetSnapshot:
        """Single per-asset REST snapshot: L5 depth + recent aggTrades batch."""

        require_utc("now", now)
        metrics = self._metrics[asset]
        metrics.rest_fallbacks += 1
        symbol = f"{asset.value}USDT"
        raw_depth, raw_trades = await asyncio.gather(
            self._transport.get_json(
                BINANCE_SPOT_DEPTH_URL,
                params={"symbol": symbol, "limit": str(DEFAULT_REST_DEPTH_LIMIT)},
            ),
            self._transport.get_json(
                BINANCE_SPOT_AGG_TRADES_URL,
                params={"symbol": symbol, "limit": str(self._rest_trade_limit)},
            ),
        )
        recv_ts = self._clock.utc_now()
        mono = self._clock.monotonic_ns()
        book, l5_imbalance = parse_rest_depth_l5(
            raw_depth,
            asset=asset,
            recv_ts=recv_ts,
            normalized_ts=recv_ts,
            recv_monotonic_ns=mono,
        )
        trades = parse_rest_aggregate_trades_batch(
            raw_trades,
            asset=asset,
            recv_ts=recv_ts,
            normalized_ts=recv_ts,
            recv_monotonic_ns=mono,
        )
        metrics.last_spot_ts = recv_ts
        metrics.last_l5_imbalance = l5_imbalance
        self._ingest_book_and_reference(asset, book, l5_imbalance=l5_imbalance, source="REST")
        for trade in trades:
            self._ingest_trade(trade)
        return BinanceAssetSnapshot(
            asset=asset,
            top_of_book=book,
            book_imbalance_l5=l5_imbalance,
            trades=trades,
            perpetual_price=metrics.last_perp_price,
            perpetual_source_ts=metrics.last_perp_ts,
            source_mode="REST",
            observed_at=now,
        )

    def ingest_ws_spot_trade(self, asset: Asset, raw: object) -> CryptoTrade:
        recv_ts = self._clock.utc_now()
        trade = parse_aggregate_trade(
            raw,
            asset=asset,
            recv_ts=recv_ts,
            normalized_ts=recv_ts,
            recv_monotonic_ns=self._clock.monotonic_ns(),
            perpetual=False,
        )
        metrics = self._metrics[asset]
        metrics.spot_trade_messages += 1
        metrics.last_spot_ts = trade.lineage.source_ts or recv_ts
        self._ingest_trade(trade)
        return trade

    def ingest_ws_spot_depth(self, asset: Asset, raw: object) -> CryptoTopOfBook:
        recv_ts = self._clock.utc_now()
        book, _ = parse_depth_top(
            raw,
            asset=asset,
            recv_ts=recv_ts,
            normalized_ts=recv_ts,
            recv_monotonic_ns=self._clock.monotonic_ns(),
            perpetual=False,
        )
        l5_imbalance = _depth_l5_imbalance_from_ws(raw)
        metrics = self._metrics[asset]
        metrics.spot_depth_messages += 1
        metrics.last_spot_ts = book.lineage.source_ts or recv_ts
        if l5_imbalance is not None:
            metrics.last_l5_imbalance = l5_imbalance
        self._ingest_book_and_reference(asset, book, l5_imbalance=l5_imbalance, source="WS")
        return book

    def ingest_ws_perp_trade(self, asset: Asset, raw: object) -> CryptoTrade:
        recv_ts = self._clock.utc_now()
        trade = parse_aggregate_trade(
            raw,
            asset=asset,
            recv_ts=recv_ts,
            normalized_ts=recv_ts,
            recv_monotonic_ns=self._clock.monotonic_ns(),
            perpetual=True,
        )
        metrics = self._metrics[asset]
        metrics.perp_trade_messages += 1
        metrics.last_perp_price = trade.price
        metrics.last_perp_ts = trade.lineage.source_ts or recv_ts
        self._feature_state.add_perpetual_trade(trade)
        if self._diagnostic_feature_state is not None:
            self._diagnostic_feature_state.add_perpetual_trade(trade)
        return trade

    def status(self) -> dict[str, object]:
        return {
            asset.value: {
                "spot_trade_messages": item.spot_trade_messages,
                "spot_depth_messages": item.spot_depth_messages,
                "perp_trade_messages": item.perp_trade_messages,
                "parse_errors": item.parse_errors,
                "rest_fallbacks": item.rest_fallbacks,
                "last_spot_ts": item.last_spot_ts.isoformat() if item.last_spot_ts else None,
                "last_perp_ts": item.last_perp_ts.isoformat() if item.last_perp_ts else None,
                "last_perp_price": str(item.last_perp_price)
                if item.last_perp_price is not None
                else None,
                "last_error": item.last_error,
            }
            for asset, item in self._metrics.items()
        }

    def _ingest_book_and_reference(
        self,
        asset: Asset,
        book: CryptoTopOfBook,
        *,
        l5_imbalance: Decimal | None,
        source: str,
    ) -> None:
        mid = (book.bid_price + book.ask_price) / _TWO
        source_ts = book.lineage.source_ts or book.lineage.recv_ts
        reference = ProxyReference(
            reference_id=f"proxy:binance:{asset.value}:{book.update_id}",
            market_id=f"asset:{asset.value}",
            asset=asset,
            value=mid,
            source=f"BINANCE_SPOT_{source}",
            source_ts=source_ts,
            recv_ts=book.lineage.recv_ts,
            effective_ts=source_ts,
        )
        self._feature_state.add_reference(reference)
        self._feature_state.add_book(book, book_imbalance_l5=l5_imbalance)
        if self._diagnostic_feature_state is not None:
            self._diagnostic_feature_state.add_reference(reference)
            self._diagnostic_feature_state.add_book(book, book_imbalance_l5=l5_imbalance)

    def _ingest_trade(self, trade: CryptoTrade) -> None:
        self._feature_state.add_trade(trade)
        if self._diagnostic_feature_state is not None:
            self._diagnostic_feature_state.add_trade(trade)

    async def _run_spot_trades(self, asset: Asset, stop_event: asyncio.Event) -> None:
        url = stream_url(asset, "aggTrade", perpetual=False)
        await self._consume_stream(asset, url, self.ingest_ws_spot_trade, stop_event)

    async def _run_spot_depth(self, asset: Asset, stop_event: asyncio.Event) -> None:
        url = stream_url(asset, "depth@100ms", perpetual=False)
        await self._consume_stream(asset, url, self.ingest_ws_spot_depth, stop_event)

    async def _run_perp_trades(self, asset: Asset, stop_event: asyncio.Event) -> None:
        url = stream_url(asset, "aggTrade", perpetual=True)
        await self._consume_stream(asset, url, self.ingest_ws_perp_trade, stop_event)

    async def _consume_stream(
        self,
        asset: Asset,
        url: str,
        handler: object,
        stop_event: asyncio.Event,
    ) -> None:
        metrics = self._metrics[asset]
        while not stop_event.is_set():
            try:
                async for payload in self._transport.resilient_websocket_json(
                    url, retry_policy=self._retry_policy
                ):
                    if stop_event.is_set():
                        return
                    try:
                        if callable(handler):
                            handler(asset, payload)
                    except (MarketDataSchemaError, ValueError, TypeError) as exc:
                        metrics.parse_errors += 1
                        metrics.last_error = f"{type(exc).__name__}: {exc}"[:240]
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                metrics.last_error = f"{type(exc).__name__}: {exc}"[:240]
                if stop_event.is_set():
                    return
                with suppress(TimeoutError):
                    await asyncio.wait_for(stop_event.wait(), timeout=2.0)


def parse_rest_depth_l5(
    raw: object,
    *,
    asset: Asset,
    recv_ts: datetime,
    normalized_ts: datetime,
    recv_monotonic_ns: int,
) -> tuple[CryptoTopOfBook, Decimal | None]:
    """Parse Binance REST /api/v3/depth into top-of-book and L5 volume imbalance."""

    if not isinstance(raw, dict):
        raise MarketDataSchemaError("Binance depth response must be a JSON object")
    bids = raw.get("bids")
    asks = raw.get("asks")
    if (
        not isinstance(bids, list)
        or not isinstance(asks, list)
        or not bids
        or not asks
    ):
        raise MarketDataSchemaError("Binance depth response missing bids/asks")
    best_bid_price = Decimal(str(bids[0][0]))
    best_bid_qty = Decimal(str(bids[0][1]))
    best_ask_price = Decimal(str(asks[0][0]))
    best_ask_qty = Decimal(str(asks[0][1]))
    update_id = int(str(raw.get("lastUpdateId", 0)))
    book = CryptoTopOfBook(
        asset=asset,
        bid_price=best_bid_price,
        bid_quantity=best_bid_qty,
        ask_price=best_ask_price,
        ask_quantity=best_ask_qty,
        update_id=update_id,
        lineage=EventLineage(
            source=DataSource.BINANCE_SPOT,
            source_ts=recv_ts,
            recv_ts=recv_ts,
            normalized_ts=normalized_ts,
            recv_monotonic_ns=recv_monotonic_ns,
        ),
    )
    l5_imbalance = _levels_imbalance(bids[:5], asks[:5])
    return book, l5_imbalance


def parse_rest_aggregate_trades_batch(
    raw: object,
    *,
    asset: Asset,
    recv_ts: datetime,
    normalized_ts: datetime,
    recv_monotonic_ns: int,
) -> tuple[CryptoTrade, ...]:
    """Parse a full batch of REST /api/v3/aggTrades rows in chronological order."""

    if not isinstance(raw, list):
        raise MarketDataSchemaError("Binance REST aggTrades payload must be a JSON list")
    trades: list[CryptoTrade] = []
    for item in raw:
        trades.append(
            parse_rest_aggregate_trade(
                item,
                asset=asset,
                recv_ts=recv_ts,
                normalized_ts=normalized_ts,
                recv_monotonic_ns=recv_monotonic_ns,
            )
        )
    trades.sort(key=lambda t: (t.lineage.source_ts or t.lineage.recv_ts, t.trade_id))
    return tuple(trades)


def _depth_l5_imbalance_from_ws(raw: object) -> Decimal | None:
    if not isinstance(raw, dict):
        return None
    bids = raw.get("b")
    asks = raw.get("a")
    if not isinstance(bids, list) or not isinstance(asks, list):
        return None
    return _levels_imbalance(bids[:5], asks[:5])


def _levels_imbalance(bids: Sequence[object], asks: Sequence[object]) -> Decimal | None:
    bid_vol = _sum_positive_quantities(bids)
    ask_vol = _sum_positive_quantities(asks)
    total = bid_vol + ask_vol
    if total <= _ZERO:
        return None
    return (bid_vol - ask_vol) / total


def _sum_positive_quantities(levels: Sequence[object]) -> Decimal:
    total = _ZERO
    for level in levels:
        if not isinstance(level, (list, tuple)) or len(level) < 2:
            continue
        try:
            qty = Decimal(str(level[1]))
        except Exception:
            continue
        if qty.is_finite() and qty > _ZERO:
            total += qty
    return total
