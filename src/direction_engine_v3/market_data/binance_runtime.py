"""Asset-level Binance Spot/Perpetual public collector for 5m directional features.

Uses only allowlisted read-only public Binance endpoints (WebSocket streams with
single-per-asset REST fallback). Never uses credentials, never submits orders,
and never converts proxy quotes into OfficialReference.
"""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Final

from direction_engine_v3.adapters.binance import (
    BinanceDepthDelta,
    BinanceDepthSnapshot,
    parse_aggregate_trade,
    parse_depth_delta,
    parse_rest_aggregate_trade,
    parse_rest_depth_snapshot,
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
    EventLineage,
)
from direction_engine_v3.market_data.errors import MarketDataSchemaError
from direction_engine_v3.market_data.retry import RetryPolicy

BINANCE_SPOT_DEPTH_URL: Final = "https://api.binance.com/api/v3/depth"
BINANCE_SPOT_AGG_TRADES_URL: Final = "https://api.binance.com/api/v3/aggTrades"
DEFAULT_REST_TRADE_LIMIT: Final = 100
DEFAULT_REST_DEPTH_LIMIT: Final = 50
_MAX_PENDING_DELTAS: Final = 256
_ZERO = Decimal("0")
_TWO = Decimal("2")


class BinanceLocalOrderBook:
    """Synchronized local order book for Binance ``@depth@100ms`` diff-depth streams.

    Follows Binance's official local-book protocol:
    1. Buffer incoming WS diff-depth deltas while unsynchronized.
    2. Fetch a REST ``/api/v3/depth`` snapshot (``lastUpdateId``).
    3. Drop buffered/incoming events with ``u <= lastUpdateId``.
    4. Require the first post-snapshot event to bridge ``U <= lastUpdateId + 1 <= u``.
    5. Require strict continuity ``U == prev_u + 1`` (or ``pu == prev_u``) thereafter.
    6. Apply ``qty == 0`` as level deletion and allow one-sided updates (empty ``b`` or ``a``).
    7. Invalidate and require resync on any sequence gap, empty side, crossed book, or reconnect.
    """

    def __init__(self, asset: Asset) -> None:
        self._asset = asset
        self._bids: dict[Decimal, Decimal] = {}
        self._asks: dict[Decimal, Decimal] = {}
        self._last_update_id: int | None = None
        self._state: str = "UNSYNCHRONIZED"
        self._awaiting_first_delta: bool = True
        self._pending_deltas: deque[BinanceDepthDelta] = deque(maxlen=_MAX_PENDING_DELTAS)
        self._sequence_gaps: int = 0
        self._resync_count: int = 0
        self._stale_snapshots_ignored: int = 0

    @property
    def state(self) -> str:
        return self._state

    @property
    def is_synchronized(self) -> bool:
        return self._state == "SYNCHRONIZED"

    @property
    def needs_resync(self) -> bool:
        return self._state != "SYNCHRONIZED"

    @property
    def last_update_id(self) -> int | None:
        return self._last_update_id

    @property
    def sequence_gaps(self) -> int:
        return self._sequence_gaps

    @property
    def resync_count(self) -> int:
        return self._resync_count

    @property
    def stale_snapshots_ignored(self) -> int:
        return self._stale_snapshots_ignored

    def reset(self, *, count_resync: bool = False) -> None:
        """Invalidate local book state on reconnect or sequence gap."""

        self._bids.clear()
        self._asks.clear()
        self._last_update_id = None
        self._state = "RESYNC_REQUIRED"
        self._awaiting_first_delta = True
        self._pending_deltas.clear()
        if count_resync:
            self._resync_count += 1

    def apply_snapshot(
        self, snapshot: BinanceDepthSnapshot
    ) -> tuple[CryptoTopOfBook | None, Decimal | None]:
        """Bootstrap or resync the local order book from a REST snapshot and replay buffer."""

        if snapshot.asset is not self._asset:
            raise ValueError("snapshot asset mismatch")
        if (
            self.is_synchronized
            and self._last_update_id is not None
            and snapshot.last_update_id <= self._last_update_id
        ):
            self._stale_snapshots_ignored += 1
            return None, None
        candidate_bids = {price: qty for price, qty in snapshot.bids if qty > _ZERO}
        candidate_asks = {price: qty for price, qty in snapshot.asks if qty > _ZERO}
        if not candidate_bids or not candidate_asks or max(candidate_bids) >= min(candidate_asks):
            if not self.is_synchronized:
                self.reset()
            return None, None
        self._bids = candidate_bids
        self._asks = candidate_asks
        self._last_update_id = snapshot.last_update_id
        self._state = "SYNCHRONIZED"
        self._awaiting_first_delta = True
        buffered = tuple(self._pending_deltas)
        self._pending_deltas.clear()

        last_lineage: EventLineage = snapshot.lineage
        for delta in buffered:
            if delta.final_update_id <= self._last_update_id:
                continue
            if not self._check_continuity(delta):
                self._sequence_gaps += 1
                self.reset(count_resync=True)
                return None, None
            self._apply_levels(delta)
            self._last_update_id = delta.final_update_id
            self._awaiting_first_delta = False
            last_lineage = delta.lineage
            if not self._validate_book_invariant():
                self.reset(count_resync=True)
                return None, None
        return self._derive_top_and_l5(last_lineage)

    def apply_delta(
        self, delta: BinanceDepthDelta
    ) -> tuple[CryptoTopOfBook | None, Decimal | None]:
        """Apply one diff-depth delta to the local order book, or buffer if unsynchronized."""

        if delta.asset is not self._asset:
            raise ValueError("delta asset mismatch")
        if not self.is_synchronized or self._last_update_id is None:
            self._pending_deltas.append(delta)
            return None, None
        if delta.final_update_id <= self._last_update_id:
            return None, None
        if not self._check_continuity(delta):
            self._sequence_gaps += 1
            self.reset(count_resync=True)
            self._pending_deltas.append(delta)
            return None, None
        self._apply_levels(delta)
        self._last_update_id = delta.final_update_id
        self._awaiting_first_delta = False
        if not self._validate_book_invariant():
            self.reset(count_resync=True)
            return None, None
        return self._derive_top_and_l5(delta.lineage)

    def _check_continuity(self, delta: BinanceDepthDelta) -> bool:
        assert self._last_update_id is not None
        expected_next = self._last_update_id + 1
        if self._awaiting_first_delta:
            return delta.first_update_id <= expected_next <= delta.final_update_id
        if delta.previous_final_update_id is not None:
            return delta.previous_final_update_id == self._last_update_id
        return delta.first_update_id == expected_next

    def _apply_levels(self, delta: BinanceDepthDelta) -> None:
        for price, qty in delta.bids:
            if qty == _ZERO:
                self._bids.pop(price, None)
            else:
                self._bids[price] = qty
        for price, qty in delta.asks:
            if qty == _ZERO:
                self._asks.pop(price, None)
            else:
                self._asks[price] = qty

    def _validate_book_invariant(self) -> bool:
        if not self._bids or not self._asks:
            return False
        return max(self._bids) < min(self._asks)

    def _derive_top_and_l5(
        self, lineage: EventLineage
    ) -> tuple[CryptoTopOfBook | None, Decimal | None]:
        if not self._validate_book_invariant() or self._last_update_id is None:
            return None, None
        sorted_bids = sorted(self._bids.items(), key=lambda item: item[0], reverse=True)
        sorted_asks = sorted(self._asks.items(), key=lambda item: item[0])
        best_bid_price, best_bid_qty = sorted_bids[0]
        best_ask_price, best_ask_qty = sorted_asks[0]
        top = CryptoTopOfBook(
            asset=self._asset,
            bid_price=best_bid_price,
            bid_quantity=best_bid_qty,
            ask_price=best_ask_price,
            ask_quantity=best_ask_qty,
            update_id=self._last_update_id,
            lineage=lineage,
        )
        bid_l5_vol = sum((qty for _, qty in sorted_bids[:5]), _ZERO)
        ask_l5_vol = sum((qty for _, qty in sorted_asks[:5]), _ZERO)
        total = bid_l5_vol + ask_l5_vol
        l5_imbalance = (bid_l5_vol - ask_l5_vol) / total if total > _ZERO else None
        return top, l5_imbalance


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
        self._local_books: dict[Asset, BinanceLocalOrderBook] = {
            asset: BinanceLocalOrderBook(asset) for asset in self._assets
        }

    def local_book(self, asset: Asset) -> BinanceLocalOrderBook:
        """Expose per-asset local book state for inspection and testing."""

        return self._local_books[asset]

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
        """Return a fresh per-asset snapshot (preferring synced WS; REST fallback if stale)."""

        require_utc("now", now)
        metrics = self._metrics[asset]
        local_book = self._local_books[asset]
        latest_book = self._feature_state.latest_book(asset)
        if latest_book is not None and local_book.is_synchronized:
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
        """Single per-asset REST snapshot: depth book bootstrap/resync + recent aggTrades batch."""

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
        book, l5_imbalance = self.apply_rest_depth_snapshot(
            asset,
            raw_depth,
            recv_ts=recv_ts,
            normalized_ts=recv_ts,
            recv_monotonic_ns=mono,
        )
        if book is None:
            raise MarketDataSchemaError("Binance REST depth snapshot failed book synchronization")
        trades = parse_rest_aggregate_trades_batch(
            raw_trades,
            asset=asset,
            recv_ts=recv_ts,
            normalized_ts=recv_ts,
            recv_monotonic_ns=mono,
        )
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

    def apply_rest_depth_snapshot(
        self,
        asset: Asset,
        raw: object,
        *,
        recv_ts: datetime | None = None,
        normalized_ts: datetime | None = None,
        recv_monotonic_ns: int | None = None,
        ingest: bool = True,
    ) -> tuple[CryptoTopOfBook | None, Decimal | None]:
        """Parse and apply a REST ``/api/v3/depth`` snapshot to the asset's local book."""

        now = recv_ts or self._clock.utc_now()
        norm = normalized_ts or now
        mono = recv_monotonic_ns if recv_monotonic_ns is not None else self._clock.monotonic_ns()
        snapshot = parse_rest_depth_snapshot(
            raw,
            asset=asset,
            recv_ts=now,
            normalized_ts=norm,
            recv_monotonic_ns=mono,
        )
        book, l5_imbalance = self._local_books[asset].apply_snapshot(snapshot)
        if book is not None:
            metrics = self._metrics[asset]
            metrics.last_spot_ts = book.lineage.source_ts or book.lineage.recv_ts
            metrics.last_l5_imbalance = l5_imbalance
            if ingest:
                self._ingest_book_and_reference(
                    asset, book, l5_imbalance=l5_imbalance, source="REST"
                )
        return book, l5_imbalance

    async def bootstrap_local_book(self, asset: Asset) -> CryptoTopOfBook | None:
        """Fetch a REST depth snapshot to synchronize or resynchronize ``asset``'s local book."""

        symbol = f"{asset.value}USDT"
        raw_depth = await self._transport.get_json(
            BINANCE_SPOT_DEPTH_URL,
            params={"symbol": symbol, "limit": str(DEFAULT_REST_DEPTH_LIMIT)},
        )
        book, _ = self.apply_rest_depth_snapshot(asset, raw_depth, ingest=True)
        return book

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

    def ingest_ws_spot_depth(self, asset: Asset, raw: object) -> CryptoTopOfBook | None:
        """Ingest one ``@depth@100ms`` diff-depth delta via the synchronized local order book."""

        recv_ts = self._clock.utc_now()
        delta = parse_depth_delta(
            raw,
            asset=asset,
            recv_ts=recv_ts,
            normalized_ts=recv_ts,
            recv_monotonic_ns=self._clock.monotonic_ns(),
            perpetual=False,
        )
        metrics = self._metrics[asset]
        metrics.spot_depth_messages += 1
        book, l5_imbalance = self._local_books[asset].apply_delta(delta)
        if book is None:
            return None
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
                "book_state": self._local_books[asset].state,
                "book_last_update_id": self._local_books[asset].last_update_id,
                "sequence_gaps": self._local_books[asset].sequence_gaps,
                "resync_count": self._local_books[asset].resync_count,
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
        """Consume ``@depth@100ms`` with local-book reset on reconnect and REST resync on gap."""

        url = stream_url(asset, "depth@100ms", perpetual=False)
        metrics = self._metrics[asset]
        local_book = self._local_books[asset]

        def _on_transport_reconnect(_attempt: int, exc: Exception) -> None:
            metrics.last_error = f"WS_RECONNECT:{type(exc).__name__}: {exc}"[:240]
            local_book.reset(count_resync=True)

        def _on_session_start(attempt: int) -> None:
            if attempt > 1 or local_book.is_synchronized:
                local_book.reset(count_resync=local_book.last_update_id is not None)

        while not stop_event.is_set():
            local_book.reset(count_resync=local_book.last_update_id is not None)
            try:
                async for payload in self._transport.resilient_websocket_json(
                    url,
                    retry_policy=self._retry_policy,
                    on_reconnect=_on_transport_reconnect,
                    on_session_start=_on_session_start,
                ):
                    if stop_event.is_set():
                        return
                    try:
                        self.ingest_ws_spot_depth(asset, payload)
                    except (MarketDataSchemaError, ValueError, TypeError) as exc:
                        metrics.parse_errors += 1
                        metrics.last_error = f"{type(exc).__name__}: {exc}"[:240]
                        continue
                    if local_book.needs_resync:
                        try:
                            await self.bootstrap_local_book(asset)
                        except asyncio.CancelledError:
                            raise
                        except Exception as exc:
                            metrics.last_error = f"RESYNC:{type(exc).__name__}: {exc}"[:240]
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                metrics.last_error = f"{type(exc).__name__}: {exc}"[:240]
                local_book.reset(count_resync=True)
                if stop_event.is_set():
                    return
                with suppress(TimeoutError):
                    await asyncio.wait_for(stop_event.wait(), timeout=2.0)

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

    snapshot = parse_rest_depth_snapshot(
        raw,
        asset=asset,
        recv_ts=recv_ts,
        normalized_ts=normalized_ts,
        recv_monotonic_ns=recv_monotonic_ns,
    )
    local_book = BinanceLocalOrderBook(asset)
    book, l5_imbalance = local_book.apply_snapshot(snapshot)
    if book is None:
        raise MarketDataSchemaError("Binance REST depth snapshot produced invalid or crossed book")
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
