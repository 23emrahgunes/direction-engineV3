"""Runtime official-reference collectors and PTB boundary resolution."""

import asyncio
from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal

from direction_engine_v3.adapters.chainlink.polybolt import (
    POLYBOLT_CHANNEL_TWAP,
    POLYBOLT_WS_URL,
    PolyBoltConnectionError,
    PolyBoltCredentials,
    PolyBoltSequenceTracker,
    PolyBoltSessionRunner,
    parse_polybolt_control_frame,
    parse_polybolt_twap_frame,
    polybolt_reconnect_decision,
)
from direction_engine_v3.adapters.chainlink.rtds import (
    RTDS_HEARTBEAT_SECONDS,
    RTDS_WS_URL,
    inspect_twap_frame,
    parse_twap_from_symbol,
    twap_subscription,
)
from direction_engine_v3.adapters.public_transport import PublicTransport
from direction_engine_v3.domain import Asset, Horizon, OfficialReference
from direction_engine_v3.domain._validation import require_utc
from direction_engine_v3.market_data.canonical import (
    PriceToBeatRecord,
    ReferenceFreshnessPolicy,
    establish_price_to_beat,
    restore_price_to_beat,
)
from direction_engine_v3.market_data.clock import SystemClock, utc_from_milliseconds
from direction_engine_v3.market_data.contracts import (
    ChainlinkTwap,
    DataSource,
    EventLineage,
    MarketDiscovery,
)
from direction_engine_v3.market_data.errors import MarketDataSchemaError, ReferenceUnavailableError
from direction_engine_v3.market_data.official import (
    BinanceHourlyCandle,
    official_reference_from_binance_hourly_candle,
    official_reference_from_chainlink_twap,
)
from direction_engine_v3.market_data.ptb_repository import (
    PriceToBeatIdentity,
    SQLitePriceToBeatRepository,
)
from direction_engine_v3.market_data.retry import RetryPolicy

_BINANCE_KLINES_URL = "https://api.binance.com/api/v3/klines"


@dataclass(frozen=True, slots=True)
class ChainlinkCollectorStatus:
    connection: str
    selected_topic: str
    subscription_status: str
    last_message_at: datetime | None
    last_source_timestamp: datetime | None
    reconnect_count: int
    message_count: int
    parse_success_count: int
    parse_failure_count: int
    subscription_snapshot_count: int
    history_size_by_asset: Mapping[str, int]
    latest_twap_by_asset: Mapping[str, str]
    last_error: str | None
    per_asset: Mapping[str, Mapping[str, object]] = field(default_factory=dict)
    provider_mode: str = "rtds"
    endpoint_url: str = RTDS_WS_URL
    sequence_gap_count: int = 0
    dropped_frame_count: int = 0
    auth_fatal: bool = False

    def as_dict(self) -> dict[str, object]:
        return {
            "connection": self.connection,
            "provider_mode": self.provider_mode,
            "endpoint_url": self.endpoint_url,
            "selected_topic": self.selected_topic,
            "subscription_status": self.subscription_status,
            "last_message_at": self.last_message_at.isoformat()
            if self.last_message_at is not None
            else None,
            "last_source_timestamp": self.last_source_timestamp.isoformat()
            if self.last_source_timestamp is not None
            else None,
            "reconnect_count": self.reconnect_count,
            "message_count": self.message_count,
            "parse_success_count": self.parse_success_count,
            "parse_failure_count": self.parse_failure_count,
            "subscription_snapshot_count": self.subscription_snapshot_count,
            "sequence_gap_count": self.sequence_gap_count,
            "dropped_frame_count": self.dropped_frame_count,
            "auth_fatal": self.auth_fatal,
            "history_size_by_asset": dict(self.history_size_by_asset),
            "latest_twap_by_asset": dict(self.latest_twap_by_asset),
            "last_error": self.last_error,
            "per_asset": {asset: dict(status) for asset, status in self.per_asset.items()},
        }


@dataclass(frozen=True, slots=True)
class BinanceHourlyCollectorStatus:
    last_request_at: datetime | None
    last_http_status: str | None
    last_market_window_start: datetime | None
    last_match_status: str | None
    last_candle_by_asset: Mapping[str, str]
    last_error: str | None

    def as_dict(self) -> dict[str, object]:
        return {
            "last_request_at": self.last_request_at.isoformat()
            if self.last_request_at is not None
            else None,
            "last_http_status": self.last_http_status,
            "last_market_window_start": self.last_market_window_start.isoformat()
            if self.last_market_window_start is not None
            else None,
            "last_match_status": self.last_match_status,
            "last_candle_by_asset": dict(self.last_candle_by_asset),
            "last_error": self.last_error,
        }


@dataclass(frozen=True, slots=True)
class PriceToBeatResolution:
    price_to_beat: PriceToBeatRecord | None
    official_reference: OfficialReference | None
    ptb_status: str
    reason: str
    restored: bool = False

    @property
    def ready(self) -> bool:
        return self.price_to_beat is not None


@dataclass(slots=True)
class _AssetCollectorState:
    connected: bool = False
    subscription_status: str = "NOT_STARTED"
    reconnect_count: int = 0
    message_count: int = 0
    parse_success_count: int = 0
    parse_failure_count: int = 0
    last_message_at: datetime | None = None
    last_source_timestamp: datetime | None = None
    last_publisher_timestamp: datetime | None = None
    latest_twap: ChainlinkTwap | None = None
    last_error: str | None = None
    filter_match_count: int = 0
    filter_mismatch_count: int = 0
    subscription_snapshot_count: int = 0
    last_filter_status: str = "NO_DATA"
    last_frame_class: str = "NO_DATA"
    last_returned_symbol: str | None = None


class ChainlinkTwapCollector:
    """Persistent Chainlink 60s-TWAP collector (PolyBolt v2 + legacy RTDS)."""

    def __init__(
        self,
        transport: PublicTransport,
        clock: SystemClock,
        *,
        assets: Sequence[Asset] = tuple(Asset),
        history_limit: int = 4096,
        retry_policy: RetryPolicy | None = None,
        provider_mode: str = "auto",
        polybolt_credentials: PolyBoltCredentials | None = None,
        polybolt_runner: PolyBoltSessionRunner | None = None,
    ) -> None:
        if history_limit < 1:
            raise ValueError("history_limit must be positive")
        mode = provider_mode.strip().lower()
        if mode not in {"auto", "polybolt", "rtds"}:
            raise ValueError("provider_mode must be 'auto', 'polybolt', or 'rtds'")
        self._transport = transport
        self._clock = clock
        self._assets = tuple(assets)
        if not self._assets or len(set(self._assets)) != len(self._assets):
            raise ValueError("assets must be a non-empty unique sequence")
        self._polybolt_credentials = polybolt_credentials
        if mode == "auto":
            self._provider_mode = (
                "polybolt"
                if (polybolt_credentials is not None or polybolt_runner is not None)
                else "rtds"
            )
        else:
            self._provider_mode = mode
        self._polybolt_runner = polybolt_runner
        if self._polybolt_runner is None and self._polybolt_credentials is not None:
            self._polybolt_runner = PolyBoltSessionRunner(credentials=self._polybolt_credentials)
        self._seq_tracker = PolyBoltSequenceTracker()
        self._auth_fatal = False
        self._history: dict[Asset, deque[ChainlinkTwap]] = {
            asset: deque(maxlen=history_limit) for asset in self._assets
        }
        self._latest: dict[Asset, ChainlinkTwap] = {}
        self._retry_policy = retry_policy or RetryPolicy(max_attempts=8)
        self._message_count = 0
        self._parse_success_count = 0
        self._parse_failure_count = 0
        self._subscription_snapshot_count = 0
        self._last_message_at: datetime | None = None
        self._last_error: str | None = None
        self._subscription_status = "NOT_STARTED"
        self._asset_state: dict[Asset, _AssetCollectorState] = {
            asset: _AssetCollectorState() for asset in self._assets
        }

    async def run(self, stop_event: asyncio.Event) -> None:
        """Run official Chainlink 60s TWAP collection via PolyBolt v2 or legacy RTDS."""

        if self._provider_mode == "polybolt":
            await self._run_polybolt(stop_event)
            return
        tasks = [
            asyncio.create_task(self._run_asset(asset, stop_event), name=f"chainlink-{asset.value}")
            for asset in self._assets
        ]
        try:
            await asyncio.gather(*tasks)
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)

    async def _run_polybolt(self, stop_event: asyncio.Event) -> None:
        if self._polybolt_runner is None:
            self._subscription_status = "AUTH_MISSING"
            self._last_error = "POLYBOLT_CREDENTIALS_MISSING"
            for state in self._asset_state.values():
                state.subscription_status = "AUTH_MISSING"
                state.last_error = "POLYBOLT_CREDENTIALS_MISSING"
            return
        attempt = 0
        while not stop_event.is_set():
            self._seq_tracker.reset()
            try:
                for state in self._asset_state.values():
                    state.connected = True
                    state.subscription_status = "SUBSCRIBED"
                self._subscription_status = "SUBSCRIBED"
                async for raw in self._polybolt_runner.stream_twap_messages(
                    self._assets, stop_event=stop_event, window_seconds=60
                ):
                    if stop_event.is_set():
                        break
                    self.handle_polybolt_message(raw)
                attempt = 0
            except asyncio.CancelledError:
                raise
            except PolyBoltConnectionError as exc:
                decision = polybolt_reconnect_decision(
                    exc.close_code, error_code=exc.error_code, attempt=attempt
                )
                self._last_error = decision.reason
                fatal_status = (
                    "CONFIG_FATAL"
                    if decision.reason.startswith("POLYBOLT_CONFIG_FATAL")
                    else "AUTH_FATAL"
                )
                for state in self._asset_state.values():
                    state.last_error = decision.reason
                    state.subscription_status = fatal_status if decision.fatal else "ERROR"
                    if not decision.fatal:
                        state.reconnect_count += 1
                if decision.fatal:
                    self._auth_fatal = True
                    self._subscription_status = fatal_status
                    return
                attempt += 1
                if not stop_event.is_set():
                    try:
                        await asyncio.wait_for(stop_event.wait(), timeout=decision.delay_seconds)
                    except TimeoutError:
                        continue
            except Exception as exc:
                self._last_error = f"{type(exc).__name__}: {exc}"[:500]
                for state in self._asset_state.values():
                    state.last_error = self._last_error
                    state.subscription_status = "ERROR"
                    state.reconnect_count += 1
                attempt += 1
                if not stop_event.is_set():
                    try:
                        await asyncio.wait_for(stop_event.wait(), timeout=5.0)
                    except TimeoutError:
                        continue
            finally:
                for state in self._asset_state.values():
                    state.connected = False

    def handle_polybolt_message(self, raw: object) -> int:
        """Parse one PolyBolt v2 JSON frame (control or price.crypto.twap data)."""

        try:
            ctrl = parse_polybolt_control_frame(raw)
        except MarketDataSchemaError as exc:
            self._record_parse_failure(None, exc)
            return 0
        if ctrl is not None:
            if ctrl.op == "error":
                self._last_error = f"POLYBOLT_ERROR:{ctrl.error_code}"
                if ctrl.fatal:
                    decision = polybolt_reconnect_decision(None, error_code=ctrl.error_code)
                    fatal_status = (
                        "CONFIG_FATAL"
                        if decision.reason.startswith("POLYBOLT_CONFIG_FATAL")
                        else "AUTH_FATAL"
                    )
                    self._auth_fatal = True
                    self._subscription_status = fatal_status
                    for state in self._asset_state.values():
                        state.subscription_status = fatal_status
                        state.last_error = self._last_error
                raise PolyBoltConnectionError(
                    ctrl.error_message or ctrl.error_code or "PolyBolt error",
                    error_code=ctrl.error_code,
                )
            if ctrl.op == "subscribed":
                self._subscription_status = "SUBSCRIBED"
            return 0

        recv_ts = self._clock.utc_now()
        try:
            frame = parse_polybolt_twap_frame(
                raw,
                window_seconds=60,
                required_provider="chainlink",
                recv_ts=recv_ts,
                normalized_ts=self._clock.utc_now(),
                recv_monotonic_ns=self._clock.monotonic_ns(),
            )
            self._seq_tracker.observe(seq=frame.seq, dropped=frame.dropped)
        except MarketDataSchemaError as exc:
            self._record_parse_failure(None, exc)
            return 0

        if frame.asset not in self._asset_state:
            return 0
        state = self._asset_state[frame.asset]
        if frame.is_snapshot:
            self._subscription_snapshot_count += 1
            state.subscription_snapshot_count += 1
        parsed = 0
        for twap in frame.twaps:
            self._record(twap)
            state.message_count += 1
            state.parse_success_count += 1
            state.last_message_at = self._clock.utc_now()
            state.last_error = None
            state.last_returned_symbol = frame.symbol
            state.last_frame_class = "SUBSCRIPTION_SNAPSHOT" if frame.is_snapshot else "LIVE_UPDATE"
            state.filter_match_count += 1
            state.last_filter_status = "FILTER_MATCH"
            parsed += 1
        if parsed:
            self._message_count += parsed
            self._parse_success_count += parsed
            self._last_message_at = self._clock.utc_now()
            self._last_error = None
        return parsed

    def live_stream_ready(
        self,
        asset: Asset,
        *,
        now: datetime,
        max_age: timedelta,
    ) -> bool:
        """Return True only when a fresh live Chainlink TWAP sample exists (distinct from PTB)."""

        require_utc("now", now)
        if max_age <= timedelta(0):
            raise ValueError("max_age must be positive")
        twap = self._latest.get(asset)
        if twap is None or twap.lineage.source_ts is None:
            return False
        age = now - twap.lineage.source_ts
        pub_age = now - twap.publisher_ts
        if age < timedelta(0) or age > max_age:
            return False
        if pub_age < timedelta(0) or pub_age > max_age:
            return False
        return twap.lineage.recv_ts <= now

    async def _run_asset(self, asset: Asset, stop_event: asyncio.Event) -> None:
        state = self._asset_state[asset]
        while not stop_event.is_set():
            try:
                state.connected = True
                state.subscription_status = "SUBSCRIBED"
                async for raw in self._transport.resilient_websocket_json(
                    RTDS_WS_URL,
                    subscription=twap_subscription(asset, window_seconds=60),
                    text_heartbeat_seconds=RTDS_HEARTBEAT_SECONDS,
                    retry_policy=self._retry_policy,
                ):
                    if stop_event.is_set():
                        break
                    self.handle_message(raw, asset_hint=asset)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                state.last_error = f"{type(exc).__name__}: {exc}"[:500]
                state.subscription_status = "ERROR"
                state.reconnect_count += 1
            finally:
                state.connected = False
            if not stop_event.is_set():
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=5.0)
                except TimeoutError:
                    continue

    def handle_message(self, raw: object, *, asset_hint: Asset | None = None) -> int:
        """Parse one RTDS message and record every valid supported 60s TWAP."""

        parsed = 0
        for payload in _iter_rtds_payloads(raw):
            intended_asset = asset_hint
            try:
                frame = inspect_twap_frame(payload, window_seconds=60)
                if frame.frame_class == "SUBSCRIPTION_SNAPSHOT":
                    self._record_subscription_snapshot(frame.asset, intended_asset)
                    continue
                recv_ts = self._clock.utc_now()
                twap = parse_twap_from_symbol(
                    payload,
                    window_seconds=60,
                    recv_ts=recv_ts,
                    normalized_ts=self._clock.utc_now(),
                    recv_monotonic_ns=self._clock.monotonic_ns(),
                )
            except MarketDataSchemaError as exc:
                self._record_parse_failure(intended_asset, exc)
                continue
            self._record(twap)
            state = self._asset_state[twap.asset]
            state.message_count += 1
            state.parse_success_count += 1
            state.last_message_at = self._clock.utc_now()
            state.last_error = None
            state.last_returned_symbol = f"{twap.asset.value}/USD"
            state.last_frame_class = "LIVE_UPDATE"
            if intended_asset is None or intended_asset is twap.asset:
                state.filter_match_count += 1
                state.last_filter_status = "FILTER_MATCH"
            else:
                intended_state = self._asset_state[intended_asset]
                intended_state.filter_mismatch_count += 1
                intended_state.last_filter_status = "FILTER_MISMATCH"
                intended_state.last_returned_symbol = f"{twap.asset.value}/USD"
                intended_state.last_error = (
                    f"FILTER_MISMATCH:intended={intended_asset.value}:"
                    f"returned={twap.asset.value}"
                )
                state.last_filter_status = "ROUTED_BY_RETURNED_SYMBOL"
            parsed += 1
        if parsed:
            self._message_count += parsed
            self._parse_success_count += parsed
            self._last_message_at = self._clock.utc_now()
            self._last_error = None
        return parsed

    def opening_twap(
        self,
        asset: Asset,
        *,
        boundary: datetime,
        tolerance: timedelta,
        max_publish_lag: timedelta | None = None,
    ) -> ChainlinkTwap | None:
        require_utc("boundary", boundary)
        history = self._history.get(asset)
        if not history:
            return None
        eligible: list[tuple[datetime, ChainlinkTwap]] = []
        for item in history:
            source_ts = item.lineage.source_ts
            if source_ts is None:
                continue
            if max_publish_lag is not None:
                pub_lag = item.publisher_ts - source_ts
                if pub_lag < timedelta(0) or pub_lag > max_publish_lag:
                    continue
            if abs(source_ts - boundary) <= tolerance:
                eligible.append((source_ts, item))
        if not eligible:
            return None
        _, best = min(
            eligible,
            key=lambda pair: (abs(pair[0] - boundary), 0 if pair[0] >= boundary else 1),
        )
        return best

    def recent_history(
        self,
        asset: Asset,
        *,
        since: datetime,
        until: datetime,
    ) -> tuple[ChainlinkTwap, ...]:
        """Return bounded in-memory Chainlink 60s TWAP samples within [since, until]."""

        require_utc("since", since)
        require_utc("until", until)
        if until < since:
            raise ValueError("until must not precede since")
        history = self._history.get(asset)
        if not history:
            return ()
        return tuple(
            item
            for item in history
            if item.lineage.source_ts is not None and since <= item.lineage.source_ts <= until
        )

    def status(self) -> ChainlinkCollectorStatus:
        per_asset = {
            asset.value: {
                "connection": "connected" if state.connected else "disconnected",
                "subscription_status": state.subscription_status,
                "reconnect_count": state.reconnect_count,
                "message_count": state.message_count,
                "parse_success_count": state.parse_success_count,
                "parse_failure_count": state.parse_failure_count,
                "subscription_snapshot_count": state.subscription_snapshot_count,
                "last_message_at": state.last_message_at.isoformat()
                if state.last_message_at is not None
                else None,
                "last_source_timestamp": state.last_source_timestamp.isoformat()
                if state.last_source_timestamp is not None
                else None,
                "last_publisher_timestamp": state.last_publisher_timestamp.isoformat()
                if state.last_publisher_timestamp is not None
                else None,
                "history_size": len(self._history.get(asset, ())),
                "latest_twap": str(state.latest_twap.value)
                if state.latest_twap is not None
                else None,
                "last_error": state.last_error,
                "filter_match_count": state.filter_match_count,
                "filter_mismatch_count": state.filter_mismatch_count,
                "last_frame_class": state.last_frame_class,
                "last_filter_status": state.last_filter_status,
                "last_returned_symbol": state.last_returned_symbol,
            }
            for asset, state in self._asset_state.items()
        }
        connected_count = sum(1 for state in self._asset_state.values() if state.connected)
        subscribed_count = sum(
            1 for state in self._asset_state.values() if state.subscription_status == "SUBSCRIBED"
        )
        error_count = sum(
            1 for state in self._asset_state.values() if state.subscription_status == "ERROR"
        )
        aggregate_subscription = (
            "SUBSCRIBED"
            if subscribed_count == len(self._assets)
            else "PARTIAL"
            if subscribed_count
            else "ERROR"
            if error_count
            else self._subscription_status
        )
        source_timestamps = [
            state.last_source_timestamp
            for state in self._asset_state.values()
            if state.last_source_timestamp is not None
        ]
        errors = [state.last_error for state in self._asset_state.values() if state.last_error]
        is_polybolt = self._provider_mode == "polybolt"
        return ChainlinkCollectorStatus(
            connection="connected" if connected_count else "disconnected",
            selected_topic=POLYBOLT_CHANNEL_TWAP if is_polybolt else "crypto_prices_twap_sixty",
            subscription_status=aggregate_subscription,
            last_message_at=self._last_message_at,
            last_source_timestamp=max(source_timestamps) if source_timestamps else None,
            reconnect_count=sum(state.reconnect_count for state in self._asset_state.values()),
            message_count=self._message_count,
            parse_success_count=self._parse_success_count,
            parse_failure_count=self._parse_failure_count,
            subscription_snapshot_count=self._subscription_snapshot_count,
            history_size_by_asset={
                asset.value: len(self._history.get(asset, ())) for asset in self._assets
            },
            latest_twap_by_asset={
                asset.value: str(twap.value) for asset, twap in self._latest.items()
            },
            last_error=errors[-1] if errors else self._last_error,
            per_asset=per_asset,
            provider_mode=self._provider_mode,
            endpoint_url=POLYBOLT_WS_URL if is_polybolt else RTDS_WS_URL,
            sequence_gap_count=self._seq_tracker.gap_count,
            dropped_frame_count=self._seq_tracker.dropped_total,
            auth_fatal=self._auth_fatal,
        )

    def _record(self, twap: ChainlinkTwap) -> None:
        source_ts = twap.lineage.source_ts
        if source_ts is None:
            return
        latest = self._latest.get(twap.asset)
        latest_source_ts = latest.lineage.source_ts if latest is not None else None
        if latest_source_ts is None or source_ts >= latest_source_ts:
            self._latest[twap.asset] = twap
            self._asset_state[twap.asset].latest_twap = twap
            self._asset_state[twap.asset].last_source_timestamp = source_ts
            self._asset_state[twap.asset].last_publisher_timestamp = twap.publisher_ts
        history = self._history.setdefault(twap.asset, deque(maxlen=4096))
        if not history or (
            history[-1].lineage.source_ts != source_ts or history[-1].value != twap.value
        ):
            history.append(twap)

    def _record_subscription_snapshot(
        self,
        returned_asset: Asset,
        intended_asset: Asset | None,
    ) -> None:
        state = self._asset_state[returned_asset]
        state.subscription_snapshot_count += 1
        state.last_frame_class = "SUBSCRIPTION_SNAPSHOT"
        state.last_returned_symbol = f"{returned_asset.value}/USD"
        if intended_asset is None or intended_asset is returned_asset:
            state.filter_match_count += 1
            state.last_filter_status = "FILTER_MATCH"
        else:
            intended_state = self._asset_state[intended_asset]
            intended_state.filter_mismatch_count += 1
            intended_state.last_filter_status = "FILTER_MISMATCH"
            intended_state.last_frame_class = "SUBSCRIPTION_SNAPSHOT"
            intended_state.last_returned_symbol = f"{returned_asset.value}/USD"
        self._subscription_snapshot_count += 1

    def _record_parse_failure(
        self,
        intended_asset: Asset | None,
        exc: MarketDataSchemaError,
    ) -> None:
        targets = (intended_asset,) if intended_asset is not None else self._assets
        for asset in targets:
            state = self._asset_state[asset]
            state.parse_failure_count += 1
            state.last_error = str(exc)[:500]
        self._parse_failure_count += 1


class BinanceHourlyOfficialCollector:
    """Rule-defined 1h candle official source; never handles proxy depth/mid."""

    def __init__(self, transport: PublicTransport, clock: SystemClock) -> None:
        self._transport = transport
        self._clock = clock
        self._last_request_at: datetime | None = None
        self._last_candle_by_asset: dict[Asset, BinanceHourlyCandle] = {}
        self._last_error: str | None = None
        self._last_http_status: str | None = None
        self._last_market_window_start: datetime | None = None
        self._last_match_status: str | None = None

    async def fetch_candle(self, discovery: MarketDiscovery) -> BinanceHourlyCandle:
        market = discovery.market
        if market.horizon is not Horizon.ONE_HOUR:
            raise ReferenceUnavailableError("Binance hourly official source is 1h-only")
        self._last_request_at = self._clock.utc_now()
        self._last_market_window_start = market.window_start
        params = {
            "symbol": f"{market.asset.value}USDT",
            "interval": "1h",
            "startTime": str(int(market.window_start.timestamp() * 1000)),
            "endTime": str(int(market.window_end.timestamp() * 1000)),
            "limit": "1",
        }
        try:
            raw = await self._transport.get_json(_BINANCE_KLINES_URL, params=params)
            self._last_http_status = "OK"
            candle = _parse_binance_hourly_candle(raw, asset=market.asset, clock=self._clock)
            self._last_candle_by_asset[market.asset] = candle
            self._last_match_status = (
                "MATCH"
                if candle.open_time == market.window_start
                else "BINANCE_HOURLY_WINDOW_MISMATCH"
            )
            self._last_error = None
            return candle
        except Exception as exc:
            self._last_http_status = "ERROR"
            self._last_error = f"{type(exc).__name__}: {exc}"
            raise

    def status(self) -> BinanceHourlyCollectorStatus:
        return BinanceHourlyCollectorStatus(
            last_request_at=self._last_request_at,
            last_http_status=self._last_http_status,
            last_market_window_start=self._last_market_window_start,
            last_match_status=self._last_match_status,
            last_candle_by_asset={
                asset.value: candle.open_time.isoformat()
                for asset, candle in self._last_candle_by_asset.items()
            },
            last_error=self._last_error,
        )


class OfficialPriceToBeatService:
    """Resolve official references and PTB without proxy fallbacks."""

    def __init__(
        self,
        *,
        repository: SQLitePriceToBeatRepository,
        chainlink: ChainlinkTwapCollector,
        binance_hourly: BinanceHourlyOfficialCollector,
        policy: ReferenceFreshnessPolicy,
    ) -> None:
        self._repository = repository
        self._chainlink = chainlink
        self._binance_hourly = binance_hourly
        self._policy = policy

    async def resolve(
        self,
        discovery: MarketDiscovery,
        *,
        observed_at: datetime,
    ) -> PriceToBeatResolution:
        require_utc("observed_at", observed_at)
        identity = _ptb_identity(discovery)
        restored = self._repository.get(identity)
        if restored is not None:
            try:
                record = restore_price_to_beat(
                    discovery,
                    restored,
                    restored_at=observed_at,
                    policy=self._policy,
                )
                return PriceToBeatResolution(
                    record,
                    record.reference,
                    "PTB_READY",
                    "PTB_RESTORED",
                    restored=True,
                )
            except ReferenceUnavailableError as exc:
                return PriceToBeatResolution(
                    None,
                    restored.reference,
                    "PTB_UNAVAILABLE",
                    f"PTB_RESTORE_REJECTED:{type(exc).__name__}",
                )

        if discovery.market.horizon is Horizon.ONE_HOUR:
            return await self._establish_hourly(discovery, identity, observed_at=observed_at)
        return self._establish_short(discovery, identity, observed_at=observed_at)

    def chainlink_status(self) -> ChainlinkCollectorStatus:
        return self._chainlink.status()

    def binance_hourly_status(self) -> BinanceHourlyCollectorStatus:
        return self._binance_hourly.status()

    def latest_official_reference(
        self,
        discovery: MarketDiscovery,
        *,
        observed_at: datetime,
    ) -> OfficialReference | None:
        """Return the current live Chainlink 60s TWAP OfficialReference for 5m/15m markets."""

        require_utc("observed_at", observed_at)
        market = discovery.market
        if market.horizon is Horizon.ONE_HOUR:
            return None
        twap = self._chainlink._latest.get(market.asset)
        if twap is None:
            return None
        payload_source_ts = twap.lineage.source_ts
        if payload_source_ts is None:
            return None
        source_age = observed_at - payload_source_ts
        publisher_age = observed_at - twap.publisher_ts
        publish_lag = twap.publisher_ts - payload_source_ts
        if (
            source_age < timedelta(0)
            or source_age > self._policy.max_source_age
            or publisher_age < timedelta(0)
            or publisher_age > self._policy.max_source_age
            or publish_lag < timedelta(0)
            or publish_lag > self._policy.max_receive_latency
            or twap.lineage.recv_ts > observed_at
        ):
            return None
        try:
            return official_reference_from_chainlink_twap(
                market,
                twap,
                recv_ts=twap.lineage.recv_ts,
                normalized_ts=twap.lineage.normalized_ts,
                is_price_to_beat=False,
            )
        except ReferenceUnavailableError:
            return None

    def _establish_short(
        self,
        discovery: MarketDiscovery,
        identity: PriceToBeatIdentity,
        *,
        observed_at: datetime,
    ) -> PriceToBeatResolution:
        market = discovery.market
        effective_tolerance = (
            min(self._policy.boundary_tolerance, timedelta(seconds=15))
            if market.horizon is Horizon.FIVE_MINUTES
            else self._policy.boundary_tolerance
        )
        twap = self._chainlink.opening_twap(
            market.asset,
            boundary=market.window_start,
            tolerance=effective_tolerance,
            max_publish_lag=self._policy.max_receive_latency,
        )
        if twap is None:
            return PriceToBeatResolution(
                None,
                None,
                "PTB_UNAVAILABLE",
                self._short_unavailable_reason(market.asset),
            )
        reference = official_reference_from_chainlink_twap(
            market,
            twap,
            recv_ts=twap.lineage.recv_ts,
            normalized_ts=twap.lineage.normalized_ts,
            is_price_to_beat=True,
        )
        return self._establish(discovery, identity, reference, observed_at=observed_at)

    async def _establish_hourly(
        self,
        discovery: MarketDiscovery,
        identity: PriceToBeatIdentity,
        *,
        observed_at: datetime,
    ) -> PriceToBeatResolution:
        try:
            candle = await self._binance_hourly.fetch_candle(discovery)
            reference = official_reference_from_binance_hourly_candle(
                discovery.market,
                candle,
                is_price_to_beat=True,
            )
        except Exception as exc:
            reason = (
                "BINANCE_HOURLY_WINDOW_MISMATCH"
                if isinstance(exc, ReferenceUnavailableError)
                else "BINANCE_HOURLY_HTTP_FAILED"
            )
            return PriceToBeatResolution(
                None,
                None,
                "PTB_UNAVAILABLE",
                f"{reason}:{type(exc).__name__}",
            )
        return self._establish(discovery, identity, reference, observed_at=observed_at)

    def live_stream_ready(self, asset: Asset, *, observed_at: datetime) -> bool:
        """Return True iff the live official Chainlink stream is fresh (distinct from PTB)."""

        return self._chainlink.live_stream_ready(
            asset,
            now=observed_at,
            max_age=self._policy.max_source_age,
        )

    def _short_unavailable_reason(self, asset: Asset) -> str:
        status = self._chainlink.status()
        if status.auth_fatal or status.subscription_status == "AUTH_FATAL":
            return "CHAINLINK_AUTH_FATAL"
        if status.subscription_status == "AUTH_MISSING":
            return "CHAINLINK_AUTH_MISSING"
        if status.message_count == 0:
            if status.last_error:
                return "CHAINLINK_SOCKET_UNAVAILABLE"
            return "CHAINLINK_NO_MESSAGES"
        if status.parse_success_count == 0 and status.parse_failure_count > 0:
            return "CHAINLINK_PARSE_FAILED"
        if status.history_size_by_asset.get(asset.value, 0) == 0:
            return "BOUNDARY_HISTORY_MISSING"
        return "BOUNDARY_SAMPLE_OUTSIDE_TOLERANCE"

    def _establish(
        self,
        discovery: MarketDiscovery,
        identity: PriceToBeatIdentity,
        reference: OfficialReference,
        *,
        observed_at: datetime,
    ) -> PriceToBeatResolution:
        try:
            if observed_at < reference.recv_ts:
                raise ReferenceUnavailableError("official reference recv_ts is in the future")
            if reference.publisher_ts is not None:
                publish_lag = reference.publisher_ts - reference.source_ts
                if publish_lag < timedelta(0) or publish_lag > self._policy.max_receive_latency:
                    raise ReferenceUnavailableError(
                        "official reference payload source_ts lags publisher_ts beyond policy"
                    )
            record = establish_price_to_beat(
                discovery,
                reference,
                observed_at=reference.recv_ts,
                persistence_id=identity.persistence_id,
                policy=self._policy,
            )
            saved = self._repository.save_once(identity, record)
            return PriceToBeatResolution(saved, saved.reference, "PTB_READY", "PTB_ESTABLISHED")
        except ReferenceUnavailableError as exc:
            if discovery.market.horizon is Horizon.ONE_HOUR and "Binance candle" in str(exc):
                reason = "BINANCE_HOURLY_WINDOW_MISMATCH"
            else:
                reason = "PTB_ESTABLISH_REJECTED"
            return PriceToBeatResolution(
                None,
                reference,
                "PTB_UNAVAILABLE",
                f"{reason}:{type(exc).__name__}",
            )


def _iter_rtds_payloads(raw: object) -> tuple[object, ...]:
    if isinstance(raw, list):
        return tuple(raw)
    return (raw,)


def _parse_binance_hourly_candle(
    raw: object,
    *,
    asset: Asset,
    clock: SystemClock,
) -> BinanceHourlyCandle:
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)) or not raw:
        raise MarketDataSchemaError("Binance klines response was not a non-empty array")
    first = raw[0]
    if not isinstance(first, Sequence) or isinstance(first, (str, bytes)) or len(first) < 5:
        raise MarketDataSchemaError("Binance kline row was malformed")
    try:
        open_time = utc_from_milliseconds(int(str(first[0])))
        open_price = Decimal(str(first[1]))
        close_price = Decimal(str(first[4]))
        close_time = open_time + timedelta(hours=1)
    except (ValueError, ArithmeticError) as exc:
        raise MarketDataSchemaError("Binance kline row had invalid values") from exc
    recv_ts = clock.utc_now()
    return BinanceHourlyCandle(
        asset=asset,
        open_time=open_time,
        close_time=close_time,
        open_price=open_price,
        close_price=close_price,
        lineage=EventLineage(
            source=DataSource.BINANCE_SPOT,
            source_ts=open_time,
            recv_ts=recv_ts,
            normalized_ts=recv_ts,
            recv_monotonic_ns=clock.monotonic_ns(),
        ),
    )


def _ptb_identity(discovery: MarketDiscovery) -> PriceToBeatIdentity:
    market = discovery.market
    return PriceToBeatIdentity(
        market.asset,
        market.horizon,
        market.market_id,
        market.condition_id,
        market.window_start,
        market.settlement_source,
    )
