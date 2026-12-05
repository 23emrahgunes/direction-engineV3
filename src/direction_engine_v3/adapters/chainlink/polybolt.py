"""Polymarket PolyBolt v2 (wss://ws-live-v2.polymarket.com/ws) Chainlink TWAP adapter.

Implements the documented 2026 PolyBolt v2 protocol for official Chainlink 60s TWAP feeds:
- Authenticated L2 handshake ({"op": "auth", ...} -> {"op": "authed", ...})
- Batch subscription to channel ``price.crypto.twap`` (60s window only, <=64 subs/conn)
- Lowercase no-slash symbols (btcusd, ethusd, solusd, xrpusd)
- Explicit provider verification (source == "chainlink"); non-Chainlink sources fail closed
- Exact decimal ``full_accuracy_value`` parsing (no E18 integer scaling assumption)
- Sequence & dropped-frame tracking and documented close-code reconnect policy
- Strict secret redaction: credentials are never logged, formatted, or sent via PublicTransport
"""

from __future__ import annotations

import asyncio
import json
import os
import random
from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Final

import aiohttp

from direction_engine_v3.adapters._parsing import (
    require_int,
    require_object,
    require_sequence,
    require_str,
)
from direction_engine_v3.domain import Asset
from direction_engine_v3.market_data import (
    ChainlinkTwap,
    DataSource,
    EventLineage,
    MarketDataSchemaError,
    utc_from_milliseconds,
)

POLYBOLT_WS_URL: Final = "wss://ws-live-v2.polymarket.com/ws"
POLYBOLT_CHANNEL_TWAP: Final = "price.crypto.twap"
POLYBOLT_SUPPORTED_WINDOWS: Final[frozenset[int]] = frozenset({60})
POLYBOLT_MAX_SUBSCRIPTIONS: Final = 64
POLYBOLT_MAX_AUTH_FRAMES: Final = 8
POLYBOLT_SERVER_PING_SECONDS: Final = 25.0
POLYBOLT_APP_PING_SECONDS: Final = 30.0
POLYBOLT_SILENCE_TIMEOUT_SECONDS: Final = 90.0

POLYBOLT_CLOSE_AUTH_FAILED: Final = 4001
POLYBOLT_CLOSE_SLOW_CONSUMER: Final = 4002
POLYBOLT_CLOSE_DRAINING: Final = 4003
POLYBOLT_CLOSE_POLICY_BREACH: Final = 4008

_SYMBOL_TO_ASSET: Final[dict[str, Asset]] = {
    f"{asset.value.lower()}usd": asset for asset in Asset
}
_MAX_VALUE_DIVERGENCE_RATIO: Final = Decimal("0.01")


@dataclass(frozen=True, slots=True)
class PolyBoltCredentials:
    """CLOB L2 + Chainlink API credentials for PolyBolt v2 read-only authentication.

    Effective 2026-11-30T00:00:00Z, Chainlink-served PolyBolt subscriptions require
    ``chainlink_api_key`` in the auth handshake alongside CLOB L2 credentials.
    ``__repr__`` and ``__str__`` intentionally redact all secret fields.
    """

    api_key: str
    secret: str
    passphrase: str
    chainlink_api_key: str | None = None

    def __post_init__(self) -> None:
        for field_name in ("api_key", "secret", "passphrase"):
            value = getattr(self, field_name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"PolyBolt {field_name} must be a non-empty string")
        if self.chainlink_api_key is not None and (
            not isinstance(self.chainlink_api_key, str) or not self.chainlink_api_key.strip()
        ):
            raise ValueError("PolyBolt chainlink_api_key must be a non-empty string when provided")

    def __repr__(self) -> str:
        return (
            "PolyBoltCredentials(api_key=<redacted>, secret=<redacted>, "
            "passphrase=<redacted>, chainlink_api_key=<redacted>)"
        )

    def __str__(self) -> str:
        return self.__repr__()

    @classmethod
    def from_env(
        cls,
        env: Mapping[str, str] | None = None,
        *,
        require_chainlink_api_key: bool = False,
    ) -> PolyBoltCredentials | None:
        """Load credentials from environment without logging or fabricating defaults."""

        source = os.environ if env is None else env
        api_key = (
            source.get("POLYBOLT_API_KEY")
            or source.get("POLYMARKET_API_KEY")
            or ""
        ).strip()
        secret = (
            source.get("POLYBOLT_API_SECRET")
            or source.get("POLYMARKET_API_SECRET")
            or ""
        ).strip()
        passphrase = (
            source.get("POLYBOLT_API_PASSPHRASE")
            or source.get("POLYMARKET_API_PASSPHRASE")
            or ""
        ).strip()
        chainlink_api_key = (
            source.get("POLYBOLT_CHAINLINK_API_KEY")
            or source.get("CHAINLINK_API_KEY")
            or ""
        ).strip()
        if not (api_key and secret and passphrase):
            return None
        if require_chainlink_api_key and not chainlink_api_key:
            return None
        return cls(
            api_key=api_key,
            secret=secret,
            passphrase=passphrase,
            chainlink_api_key=chainlink_api_key or None,
        )


@dataclass(frozen=True, slots=True)
class PolyBoltControlMessage:
    """Parsed PolyBolt v2 control/handshake/heartbeat/error frame."""

    op: str
    rid: str | None
    error_code: str | None = None
    error_message: str | None = None
    fatal: bool = False
    retry_fresh_connection: bool = False


@dataclass(frozen=True, slots=True)
class PolyBoltParsedFrame:
    """Parsed PolyBolt v2 data frame with sequence, drop, and provider provenance."""

    channel: str
    seq: int
    publisher_ts: datetime
    is_snapshot: bool
    dropped: int
    source_provider: str
    symbol: str
    asset: Asset
    twaps: tuple[ChainlinkTwap, ...]


@dataclass(frozen=True, slots=True)
class PolyBoltReconnectDecision:
    """Reconnect action for a PolyBolt v2 close code or auth error."""

    should_reconnect: bool
    fatal: bool
    fresh_connection: bool
    delay_seconds: float
    reason: str


class PolyBoltSequenceTracker:
    """Per-connection monotonic sequence and dropped-frame tracker."""

    def __init__(self) -> None:
        self._last_seq: int | None = None
        self._gap_count = 0
        self._dropped_total = 0

    def reset(self) -> None:
        self._last_seq = None

    def observe(self, *, seq: int, dropped: int = 0) -> int:
        """Record one frame's seq/dropped values and return any detected sequence gap."""

        if seq < 1:
            raise MarketDataSchemaError("PolyBolt seq must be >= 1")
        if dropped < 0:
            raise MarketDataSchemaError("PolyBolt dropped count must be >= 0")
        gap = 0
        if self._last_seq is not None and seq > self._last_seq + 1:
            gap = seq - self._last_seq - 1
            self._gap_count += gap
        self._last_seq = seq
        self._dropped_total += dropped
        return gap

    @property
    def last_seq(self) -> int | None:
        return self._last_seq

    @property
    def gap_count(self) -> int:
        return self._gap_count

    @property
    def dropped_total(self) -> int:
        return self._dropped_total


def polybolt_symbol(asset: Asset) -> str:
    """Convert canonical Asset into PolyBolt lowercase no-slash symbol."""

    if not isinstance(asset, Asset):
        raise TypeError("asset must be an Asset")
    return f"{asset.value.lower()}usd"


def polybolt_auth_frame(
    credentials: PolyBoltCredentials,
    *,
    rid: str = "a1",
    require_chainlink_api_key: bool = False,
) -> dict[str, object]:
    """Construct the documented PolyBolt v2 L2 auth frame (post-2026-11-30 schema)."""

    if not isinstance(credentials, PolyBoltCredentials):
        raise TypeError("credentials must be PolyBoltCredentials")
    if not rid or rid != rid.strip():
        raise ValueError("rid must be a non-empty trimmed string")
    if require_chainlink_api_key and not (
        credentials.chainlink_api_key and credentials.chainlink_api_key.strip()
    ):
        raise ValueError(
            "PolyBolt Chainlink subscriptions require chainlink_api_key effective 2026-11-30T00:00Z"
        )
    auth_payload: dict[str, object] = {
        "apiKey": credentials.api_key,
        "secret": credentials.secret,
        "passphrase": credentials.passphrase,
    }
    frame: dict[str, object] = {
        "op": "auth",
        "rid": rid,
        "auth": auth_payload,
    }
    if credentials.chainlink_api_key is not None:
        frame["chainlink_api_key"] = credentials.chainlink_api_key
    return frame


def polybolt_twap_subscribe_frame(
    assets: Sequence[Asset],
    *,
    window_seconds: int = 60,
    provider: str = "chainlink",
    rid: str = "s1",
) -> dict[str, object]:
    """Build a batch PolyBolt v2 subscription for Chainlink 60s TWAP streams."""

    if window_seconds not in POLYBOLT_SUPPORTED_WINDOWS:
        raise ValueError("PolyBolt v2 supports only 60-second crypto TWAP windows")
    if not assets:
        raise ValueError("assets must be non-empty")
    if len(set(assets)) != len(assets):
        raise ValueError("assets must be unique")
    if len(assets) > POLYBOLT_MAX_SUBSCRIPTIONS:
        raise ValueError(
            f"PolyBolt supports at most {POLYBOLT_MAX_SUBSCRIPTIONS} subscriptions per connection"
        )
    if not provider or provider.strip().lower() != "chainlink":
        raise ValueError("official short-horizon TWAP provider must be 'chainlink'")
    if not rid or rid != rid.strip():
        raise ValueError("rid must be a non-empty trimmed string")

    subscriptions: list[dict[str, object]] = []
    for asset in assets:
        subscriptions.append(
            {
                "channel": POLYBOLT_CHANNEL_TWAP,
                "filter": {
                    "symbol": polybolt_symbol(asset),
                    "window_seconds": window_seconds,
                    "provider": "chainlink",
                },
            }
        )
    return {
        "op": "subscribe",
        "rid": rid,
        "subscriptions": subscriptions,
    }


def polybolt_ping_frame(*, rid: str | None = None) -> dict[str, object]:
    """Build an optional PolyBolt v2 application-level heartbeat ping frame."""

    frame: dict[str, object] = {"op": "ping"}
    if rid is not None:
        frame["rid"] = rid
    return frame


_POLYBOLT_AUTH_FATAL_ERRORS: Final[frozenset[str]] = frozenset(
    {
        "auth_invalid",
        "auth_attempts",
        "unauthorized",
        "forbidden",
        "chainlink_api_key_required",
        "missing_chainlink_api_key",
        "invalid_chainlink_api_key",
        "api_key_required",
        "missing_api_key",
        "invalid_api_key",
        "invalid_credentials",
        "credentials_required",
    }
)
_POLYBOLT_CONFIG_FATAL_ERRORS: Final[frozenset[str]] = frozenset(
    {
        "provider_required",
        "missing_provider",
        "invalid_provider",
        "unsupported_provider",
        "invalid_subscription",
        "invalid_filter",
        "invalid_channel",
        "invalid_symbol",
        "invalid_window",
        "invalid_request",
        "bad_request",
        "schema_error",
        "validation_error",
    }
)
_POLYBOLT_TRANSIENT_ERRORS: Final[frozenset[str]] = frozenset(
    {
        "rate_limited",
        "too_many_requests",
        "temporarily_unavailable",
        "service_unavailable",
        "internal_error",
        "timeout",
        "server_error",
    }
)


def _classify_polybolt_error(error_code: str | None) -> str | None:
    if not error_code:
        return None
    normalized = error_code.strip().lower()
    if not normalized:
        return None
    if normalized == "policy_breach":
        return "POLICY_BREACH"
    if normalized in {"auth_unavailable", "auth_required"}:
        return "AUTH_RETRY"
    if normalized in _POLYBOLT_TRANSIENT_ERRORS:
        return "TRANSIENT"
    if (
        normalized in _POLYBOLT_AUTH_FATAL_ERRORS
        or "api_key" in normalized
        or "chainlink_key" in normalized
        or "_key" in normalized
        or "key_" in normalized
        or "credential" in normalized
        or "unauthorized" in normalized
        or "forbidden" in normalized
    ):
        return "AUTH_FATAL"
    if (
        normalized in _POLYBOLT_CONFIG_FATAL_ERRORS
        or "provider" in normalized
        or "schema" in normalized
        or "filter" in normalized
        or "subscription" in normalized
        or normalized.startswith(("invalid_", "missing_", "unsupported_", "bad_"))
    ):
        return "CONFIG_FATAL"
    return "UNKNOWN_ERROR"


def parse_polybolt_control_frame(raw: object) -> PolyBoltControlMessage | None:
    """Parse PolyBolt v2 control/auth/heartbeat/error frames; return None for data frames."""

    payload = require_object(raw)
    op_raw = payload.get("op")
    if op_raw is None:
        return None
    op = require_str(payload, "op").lower()
    rid_raw = payload.get("rid")
    rid = str(rid_raw) if rid_raw is not None else None
    if op in {"authed", "subscribed", "unsubscribed", "pong", "ping"}:
        return PolyBoltControlMessage(op=op, rid=rid)
    if op == "error":
        code_raw = payload.get("code") or payload.get("error")
        code = str(code_raw).strip().lower() if code_raw is not None else "unknown_error"
        msg_raw = payload.get("message") or payload.get("msg")
        msg = str(msg_raw) if msg_raw is not None else code
        category = _classify_polybolt_error(code)
        fatal = category in {"AUTH_FATAL", "POLICY_BREACH", "CONFIG_FATAL", "UNKNOWN_ERROR"}
        retry_fresh = category in {"AUTH_RETRY", "TRANSIENT"}
        return PolyBoltControlMessage(
            op="error",
            rid=rid,
            error_code=code,
            error_message=msg,
            fatal=fatal,
            retry_fresh_connection=retry_fresh,
        )
    raise MarketDataSchemaError(f"unsupported PolyBolt control op: {op!r}")


def _extract_polybolt_provider(obj: Mapping[str, object], *, required: bool) -> str | None:
    has_provider = "provider" in obj and obj.get("provider") is not None
    has_source = "source" in obj and obj.get("source") is not None
    if not has_provider and not has_source:
        if required:
            raise MarketDataSchemaError("PolyBolt TWAP payload requires provider/source")
        return None
    provider_val = require_str(obj, "provider").lower() if has_provider else None
    source_val = require_str(obj, "source").lower() if has_source else None
    if provider_val is not None and source_val is not None and provider_val != source_val:
        raise MarketDataSchemaError(
            f"PolyBolt TWAP provider/source conflict: {provider_val!r} != {source_val!r}"
        )
    return provider_val if provider_val is not None else source_val


def parse_polybolt_twap_frame(
    raw: object,
    *,
    window_seconds: int = 60,
    required_provider: str = "chainlink",
    recv_ts: datetime,
    normalized_ts: datetime,
    recv_monotonic_ns: int,
) -> PolyBoltParsedFrame:
    """Parse one PolyBolt v2 ``price.crypto.twap`` snapshot or live update frame."""

    if window_seconds not in POLYBOLT_SUPPORTED_WINDOWS:
        raise ValueError("PolyBolt v2 supports only 60-second crypto TWAP windows")
    envelope = require_object(raw)
    version = require_int(envelope, "v")
    if version != 1:
        raise MarketDataSchemaError(f"unsupported PolyBolt protocol version: {version}")
    channel = require_str(envelope, "channel")
    if channel != POLYBOLT_CHANNEL_TWAP:
        raise MarketDataSchemaError(f"unexpected PolyBolt channel: {channel!r}")
    seq = require_int(envelope, "seq")
    if seq < 1:
        raise MarketDataSchemaError("PolyBolt seq must be >= 1")
    publisher_ts = utc_from_milliseconds(require_int(envelope, "ts"))
    raw_snapshot = envelope.get("snapshot", False)
    if not isinstance(raw_snapshot, bool):
        raise MarketDataSchemaError("PolyBolt snapshot flag must be boolean")
    raw_dropped = envelope.get("dropped", 0)
    if isinstance(raw_dropped, bool) or not isinstance(raw_dropped, int) or raw_dropped < 0:
        raise MarketDataSchemaError("PolyBolt dropped must be a non-negative integer")

    payload = require_object(envelope.get("payload"), "payload")
    symbol_raw = require_str(payload, "symbol")
    asset = _asset_from_polybolt_symbol(symbol_raw)
    provider = _extract_polybolt_provider(payload, required=True)
    assert provider is not None
    if provider != required_provider.strip().lower():
        raise MarketDataSchemaError(
            f"PolyBolt TWAP provider mismatch: expected {required_provider!r}, got {provider!r}"
        )
    if "window_seconds" in payload:
        payload_window = require_int(payload, "window_seconds")
        if payload_window != window_seconds:
            raise MarketDataSchemaError(
                f"PolyBolt TWAP window_seconds mismatch: {payload_window} != {window_seconds}"
            )

    records: list[Mapping[str, object]] = []
    if "data" in payload:
        data_items = require_sequence(payload.get("data"), "payload.data")
        for idx, item in enumerate(data_items):
            records.append(require_object(item, f"payload.data[{idx}]"))
    else:
        records.append(payload)

    twaps: list[ChainlinkTwap] = []
    for record in records:
        item_provider = _extract_polybolt_provider(record, required=False)
        if item_provider is not None and item_provider != required_provider.strip().lower():
            raise MarketDataSchemaError(
                f"PolyBolt TWAP record provider mismatch: {item_provider!r}"
            )
        source_ts = utc_from_milliseconds(require_int(record, "timestamp"))
        exact_price = _parse_exact_decimal_price(record)
        twaps.append(
            ChainlinkTwap(
                asset=asset,
                value=exact_price,
                window_seconds=window_seconds,
                publisher_ts=publisher_ts,
                lineage=EventLineage(
                    source=DataSource.CHAINLINK_POLYBOLT,
                    source_ts=source_ts,
                    recv_ts=recv_ts,
                    normalized_ts=normalized_ts,
                    recv_monotonic_ns=recv_monotonic_ns,
                ),
            )
        )
    return PolyBoltParsedFrame(
        channel=channel,
        seq=seq,
        publisher_ts=publisher_ts,
        is_snapshot=raw_snapshot,
        dropped=raw_dropped,
        source_provider=provider,
        symbol=polybolt_symbol(asset),
        asset=asset,
        twaps=tuple(twaps),
    )


def polybolt_reconnect_decision(
    close_code: int | None,
    *,
    error_code: str | None = None,
    attempt: int = 0,
    jitter_ratio: float | None = None,
) -> PolyBoltReconnectDecision:
    """Compute documented PolyBolt v2 reconnect behavior for close/error codes."""

    if attempt < 0:
        raise ValueError("attempt must be non-negative")
    jitter = random.random() if jitter_ratio is None else max(0.0, min(1.0, float(jitter_ratio)))
    normalized_error = error_code.strip().lower() if error_code else None
    error_category = _classify_polybolt_error(normalized_error)

    if close_code == POLYBOLT_CLOSE_AUTH_FAILED or error_category == "AUTH_FATAL":
        return PolyBoltReconnectDecision(
            should_reconnect=False,
            fatal=True,
            fresh_connection=False,
            delay_seconds=0.0,
            reason=f"POLYBOLT_AUTH_FATAL:{normalized_error or close_code}",
        )
    if close_code == POLYBOLT_CLOSE_POLICY_BREACH or error_category == "POLICY_BREACH":
        return PolyBoltReconnectDecision(
            should_reconnect=False,
            fatal=True,
            fresh_connection=False,
            delay_seconds=0.0,
            reason=f"POLYBOLT_POLICY_BREACH:{normalized_error or close_code}",
        )
    if error_category == "CONFIG_FATAL":
        return PolyBoltReconnectDecision(
            should_reconnect=False,
            fatal=True,
            fresh_connection=False,
            delay_seconds=0.0,
            reason=f"POLYBOLT_CONFIG_FATAL:{normalized_error}",
        )
    if error_category == "AUTH_RETRY":
        delay = min(30.0, round(2.0 * (2 ** min(attempt, 4)) * (0.75 + 0.25 * jitter), 3))
        return PolyBoltReconnectDecision(
            should_reconnect=True,
            fatal=False,
            fresh_connection=True,
            delay_seconds=delay,
            reason=f"POLYBOLT_{(normalized_error or 'AUTH_RETRY').upper()}",
        )
    if close_code == POLYBOLT_CLOSE_DRAINING:
        return PolyBoltReconnectDecision(
            should_reconnect=True,
            fatal=False,
            fresh_connection=True,
            delay_seconds=round(jitter * 10.0, 3),
            reason="POLYBOLT_SERVER_DRAINING_4003",
        )
    if close_code == POLYBOLT_CLOSE_SLOW_CONSUMER:
        delay = min(30.0, round(1.0 + (2.0 ** min(attempt, 4)) * (0.5 + 0.5 * jitter), 3))
        return PolyBoltReconnectDecision(
            should_reconnect=True,
            fatal=False,
            fresh_connection=True,
            delay_seconds=delay,
            reason="POLYBOLT_SLOW_CONSUMER_4002",
        )
    if error_category == "TRANSIENT":
        delay = min(30.0, round((2.0 ** min(attempt, 5)) * (0.75 + 0.25 * jitter), 3))
        return PolyBoltReconnectDecision(
            should_reconnect=True,
            fatal=False,
            fresh_connection=True,
            delay_seconds=delay,
            reason=f"POLYBOLT_TRANSIENT:{normalized_error}",
        )
    if normalized_error is not None and close_code is None:
        return PolyBoltReconnectDecision(
            should_reconnect=False,
            fatal=True,
            fresh_connection=False,
            delay_seconds=0.0,
            reason=f"POLYBOLT_CONFIG_FATAL:{normalized_error}",
        )
    delay = min(30.0, round((2.0 ** min(attempt, 5)) * (0.75 + 0.25 * jitter), 3))
    return PolyBoltReconnectDecision(
        should_reconnect=True,
        fatal=False,
        fresh_connection=True,
        delay_seconds=delay,
        reason=f"POLYBOLT_RECONNECT:{close_code if close_code is not None else 'NETWORK'}",
    )


class PolyBoltSessionRunner:
    """Dedicated authenticated PolyBolt v2 WebSocket runner (separate from PublicTransport)."""

    def __init__(
        self,
        *,
        credentials: PolyBoltCredentials,
        ws_url: str = POLYBOLT_WS_URL,
        app_ping_seconds: float = POLYBOLT_APP_PING_SECONDS,
        silence_timeout_seconds: float = POLYBOLT_SILENCE_TIMEOUT_SECONDS,
        connect_timeout_seconds: float = 15.0,
    ) -> None:
        self._credentials = credentials
        self._ws_url = ws_url
        self._app_ping_seconds = app_ping_seconds
        self._silence_timeout_seconds = silence_timeout_seconds
        self._connect_timeout_seconds = connect_timeout_seconds

    async def stream_twap_messages(
        self,
        assets: Sequence[Asset],
        *,
        stop_event: asyncio.Event,
        window_seconds: int = 60,
    ) -> AsyncIterator[Mapping[str, object]]:
        """Authenticate, subscribe, send heartbeats, and yield raw JSON frames."""

        timeout = aiohttp.ClientTimeout(total=None, connect=self._connect_timeout_seconds)
        async with (
            aiohttp.ClientSession(timeout=timeout) as session,
            session.ws_connect(
                self._ws_url,
                heartbeat=POLYBOLT_SERVER_PING_SECONDS,
                autoping=True,
                receive_timeout=self._silence_timeout_seconds,
            ) as ws,
        ):
            await ws.send_json(polybolt_auth_frame(self._credentials, rid="a1"))
            authed = False
            while not stop_event.is_set() and not authed:
                msg = await ws.receive(timeout=self._connect_timeout_seconds)
                if msg.type in {
                    aiohttp.WSMsgType.CLOSE,
                    aiohttp.WSMsgType.CLOSING,
                    aiohttp.WSMsgType.CLOSED,
                }:
                    raise PolyBoltConnectionError(
                        f"PolyBolt closed during auth (code={ws.close_code})",
                        close_code=ws.close_code,
                    )
                if msg.type != aiohttp.WSMsgType.TEXT:
                    continue
                parsed = json.loads(msg.data)
                ctrl = parse_polybolt_control_frame(parsed)
                if ctrl is None:
                    continue
                if ctrl.op == "authed":
                    authed = True
                    break
                if ctrl.op == "error":
                    raise PolyBoltConnectionError(
                        f"PolyBolt auth failed: {ctrl.error_code}",
                        close_code=ws.close_code,
                        error_code=ctrl.error_code,
                    )
            if not authed:
                return
            await ws.send_json(
                polybolt_twap_subscribe_frame(
                    assets,
                    window_seconds=window_seconds,
                    provider="chainlink",
                    rid="s1",
                )
            )
            ping_task = asyncio.create_task(self._heartbeat_loop(ws, stop_event))
            try:
                while not stop_event.is_set():
                    msg = await ws.receive(timeout=self._silence_timeout_seconds)
                    if msg.type == aiohttp.WSMsgType.TEXT:
                        frame = json.loads(msg.data)
                        if isinstance(frame, Mapping):
                            yield frame
                    elif msg.type in {
                        aiohttp.WSMsgType.CLOSE,
                        aiohttp.WSMsgType.CLOSING,
                        aiohttp.WSMsgType.CLOSED,
                    }:
                        raise PolyBoltConnectionError(
                            f"PolyBolt closed (code={ws.close_code})",
                            close_code=ws.close_code,
                        )
                    elif msg.type == aiohttp.WSMsgType.ERROR:
                        raise PolyBoltConnectionError(
                            "PolyBolt websocket error",
                            close_code=ws.close_code,
                        )
            finally:
                ping_task.cancel()
                await asyncio.gather(ping_task, return_exceptions=True)

    async def _heartbeat_loop(
        self,
        ws: aiohttp.ClientWebSocketResponse,
        stop_event: asyncio.Event,
    ) -> None:
        seq = 0
        while not stop_event.is_set() and not ws.closed:
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=self._app_ping_seconds)
                return
            except TimeoutError:
                seq += 1
                await ws.send_json(polybolt_ping_frame(rid=f"p{seq}"))


class PolyBoltConnectionError(RuntimeError):
    """Structured PolyBolt v2 disconnect/auth error carrying close & error codes."""

    def __init__(
        self,
        message: str,
        *,
        close_code: int | None = None,
        error_code: str | None = None,
    ) -> None:
        super().__init__(message)
        self.close_code = close_code
        self.error_code = error_code


def _asset_from_polybolt_symbol(raw_symbol: str) -> Asset:
    cleaned = raw_symbol.strip().lower().replace("/", "").replace("-", "")
    asset = _SYMBOL_TO_ASSET.get(cleaned)
    if asset is None:
        raise MarketDataSchemaError(f"unsupported PolyBolt TWAP symbol: {raw_symbol!r}")
    return asset


def _parse_exact_decimal_price(record: Mapping[str, object]) -> Decimal:
    """Parse PolyBolt exact decimal string ``full_accuracy_value`` and cross-check ``value``."""

    raw_full = record.get("full_accuracy_value")
    raw_value = record.get("value")
    if raw_full is None:
        raise MarketDataSchemaError("PolyBolt TWAP record missing full_accuracy_value")
    if not isinstance(raw_full, str) or not raw_full.strip():
        raise MarketDataSchemaError(
            "PolyBolt full_accuracy_value must be a non-empty exact decimal string"
        )
    try:
        full_val = Decimal(raw_full.strip())
    except InvalidOperation as exc:
        raise MarketDataSchemaError("PolyBolt full_accuracy_value is not valid Decimal") from exc
    if not full_val.is_finite() or full_val <= 0:
        raise MarketDataSchemaError("PolyBolt full_accuracy_value must be positive finite")

    if raw_value is not None:
        try:
            approx_val = Decimal(str(raw_value))
        except InvalidOperation as exc:
            raise MarketDataSchemaError("PolyBolt value is not valid Decimal") from exc
        if not approx_val.is_finite() or approx_val <= 0:
            raise MarketDataSchemaError("PolyBolt value must be positive finite")
        # Catch accidental E18 integer vs exact decimal scale mismatch fail-closed.
        if abs(full_val - approx_val) / approx_val > _MAX_VALUE_DIVERGENCE_RATIO:
            raise MarketDataSchemaError(
                "PolyBolt full_accuracy_value diverges from value beyond 1% tolerance"
            )
    return full_val
