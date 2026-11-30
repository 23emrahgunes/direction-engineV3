"""Strict translation for public Polymarket Gamma and CLOB data."""

import json
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Final

from direction_engine_v3.adapters._parsing import (
    JsonObject,
    require_bool,
    require_decimal,
    require_int,
    require_iso8601,
    require_object,
    require_sequence,
    require_str,
)
from direction_engine_v3.domain import Asset, Horizon, Market, MarketToken, OutcomeSide
from direction_engine_v3.market_data import (
    DataSource,
    EventLineage,
    FeeSchedule,
    MarketDataSchemaError,
    MarketDiscovery,
    PolymarketBook,
    PolymarketLevel,
    PolymarketResolutionEvent,
    SettlementMetadata,
    SettlementMethod,
    utc_from_milliseconds,
)

GAMMA_MARKETS_URL: Final = "https://gamma-api.polymarket.com/markets"
CLOB_BOOK_URL: Final = "https://clob.polymarket.com/book"
CLOB_FEE_RATE_URL: Final = "https://clob.polymarket.com/fee-rate"
CLOB_MARKETS_URL: Final = "https://clob.polymarket.com/clob-markets"
CLOB_WS_URL: Final = "wss://ws-subscriptions-clob.polymarket.com/ws/market"


def market_subscription(token_ids: tuple[str, ...]) -> dict[str, object]:
    """Create the documented public market-channel subscription."""

    if not token_ids or any(not token_id or token_id != token_id.strip() for token_id in token_ids):
        raise ValueError("token_ids must contain non-empty trimmed values")
    if len(set(token_ids)) != len(token_ids):
        raise ValueError("token_ids must be unique")
    return {"assets_ids": list(token_ids), "type": "market"}


def parse_gamma_market(raw: object, *, asset: Asset, horizon: Horizon) -> Market:
    """Parse identity using eventStartTime, never the market-creation startDate."""

    payload = require_object(raw)
    market, _ = _parse_gamma_identity(payload, asset=asset, horizon=horizon)
    return market


def parse_gamma_market_discovery(
    raw: object,
    *,
    event_id: str,
    asset: Asset,
    horizon: Horizon,
    recv_ts: datetime,
    normalized_ts: datetime,
    recv_monotonic_ns: int,
) -> MarketDiscovery:
    """Parse independently cross-checkable market and settlement metadata."""

    payload = require_object(raw)
    market, config = _parse_gamma_identity(payload, asset=asset, horizon=horizon)
    if horizon is Horizon.ONE_HOUR:
        method = SettlementMethod.BINANCE_CANDLE
        configuration_id = None
        reference_period_seconds = 3_600
    else:
        if config is None:
            raise MarketDataSchemaError("short-window market requires cryptoMarketConfig")
        method = SettlementMethod.CHAINLINK_TWAP
        configuration_id = require_str(payload, "cryptoMarketConfigId")
        if not require_bool(config, "twapEnabled"):
            raise MarketDataSchemaError("short-window market must enable TWAP")
        reference_period_seconds = require_int(config, "twapLookbackSeconds")
    metadata = SettlementMetadata(
        market_id=market.market_id,
        condition_id=market.condition_id,
        resolution_source=market.settlement_source,
        rules=require_str(payload, "description"),
        method=method,
        configuration_id=configuration_id,
        asset=asset,
        horizon=horizon,
        reference_period_seconds=reference_period_seconds,
        version=require_str(payload, "version"),
        lineage=EventLineage(
            source=DataSource.POLYMARKET_GAMMA,
            source_ts=require_iso8601(payload, "updatedAt"),
            recv_ts=recv_ts,
            normalized_ts=normalized_ts,
            recv_monotonic_ns=recv_monotonic_ns,
        ),
    )
    return MarketDiscovery(
        event_id=event_id,
        slug=require_str(payload, "slug"),
        question=require_str(payload, "question"),
        market=market,
        settlement=metadata,
    )


def _parse_gamma_identity(
    payload: JsonObject, *, asset: Asset, horizon: Horizon
) -> tuple[Market, JsonObject | None]:
    """Validate duplicated vendor identity fields before constructing a market."""

    outcomes = _array_field(payload, "outcomes")
    token_ids = _array_field(payload, "clobTokenIds")
    if len(outcomes) != 2 or len(token_ids) != 2:
        raise MarketDataSchemaError("binary market must contain exactly two outcomes and token IDs")
    tokens: list[MarketToken] = []
    for outcome, token_id in zip(outcomes, token_ids, strict=True):
        if not isinstance(outcome, str) or not isinstance(token_id, str):
            raise MarketDataSchemaError("outcomes and token IDs must be strings")
        normalized = outcome.strip().upper()
        aliases = {"UP": OutcomeSide.UP, "DOWN": OutcomeSide.DOWN}
        if normalized not in aliases:
            raise MarketDataSchemaError("market outcomes must map explicitly to UP and DOWN")
        tokens.append(MarketToken(token_id=token_id, outcome=aliases[normalized]))
    raw_config = payload.get("cryptoMarketConfig")
    config = None if raw_config is None else require_object(raw_config, "cryptoMarketConfig")
    if horizon is not Horizon.ONE_HOUR and config is None:
        raise MarketDataSchemaError("short-window market requires cryptoMarketConfig")
    if config is not None:
        if require_str(config, "asset") != asset.value.lower():
            raise MarketDataSchemaError("cryptoMarketConfig asset does not match requested asset")
        if require_str(config, "duration") != horizon.value:
            raise MarketDataSchemaError(
                "cryptoMarketConfig duration does not match requested horizon"
            )
        if require_str(payload, "cryptoMarketConfigId") != require_str(config, "id"):
            raise MarketDataSchemaError("crypto market configuration IDs do not match")
    market = Market(
        market_id=require_str(payload, "id"),
        condition_id=require_str(payload, "conditionId"),
        asset=asset,
        horizon=horizon,
        tokens=tuple(tokens),
        window_start=require_iso8601(payload, "eventStartTime"),
        window_end=require_iso8601(payload, "endDate"),
        settlement_source=require_str(payload, "resolutionSource"),
    )
    return market, config


def parse_clob_book(
    raw: object,
    *,
    recv_ts: datetime,
    normalized_ts: datetime,
    recv_monotonic_ns: int,
) -> PolymarketBook:
    payload = require_object(raw)
    return PolymarketBook(
        condition_id=require_str(payload, "market"),
        token_id=require_str(payload, "asset_id"),
        bids=_levels(payload.get("bids"), "bids", reverse=True),
        asks=_levels(payload.get("asks"), "asks", reverse=False),
        checksum=require_str(payload, "hash"),
        minimum_order_size=require_decimal(payload, "min_order_size"),
        tick_size=require_decimal(payload, "tick_size"),
        lineage=EventLineage(
            source=DataSource.POLYMARKET_CLOB,
            source_ts=utc_from_milliseconds(require_int(payload, "timestamp")),
            recv_ts=recv_ts,
            normalized_ts=normalized_ts,
            recv_monotonic_ns=recv_monotonic_ns,
        ),
    )


def parse_fee_schedule(
    raw: object,
    *,
    condition_id: str,
    recv_ts: datetime,
    normalized_ts: datetime,
    recv_monotonic_ns: int,
) -> FeeSchedule:
    """Parse current CLOB fee data without hard-coded fee assumptions."""

    payload = require_object(raw)
    fee = require_object(payload.get("fd"), "fd")
    return FeeSchedule(
        condition_id=condition_id,
        maker_base_bps=require_decimal(payload, "mbf"),
        taker_base_bps=require_decimal(payload, "tbf"),
        rate=_optional_decimal(fee, "r"),
        exponent=_optional_decimal(fee, "e"),
        lineage=EventLineage(
            source=DataSource.POLYMARKET_CLOB,
            source_ts=None,
            recv_ts=recv_ts,
            normalized_ts=normalized_ts,
            recv_monotonic_ns=recv_monotonic_ns,
        ),
    )


POLYMARKET_CLOB_V3_FEE_EFFECTIVE_AT: Final = datetime(2026, 11, 20, 23, 59, tzinfo=UTC)
POLYMARKET_CLOB_V2_FEE_EFFECTIVE_AT: Final = datetime(2026, 4, 28, 11, 0, tzinfo=UTC)
POLYMARKET_CLOB_V1_FEE_EFFECTIVE_AT: Final = datetime(2026, 1, 6, 0, 0, tzinfo=UTC)
_POLYMARKET_CRYPTO_V3_BTC_SHORT_RATE: Final = Decimal("0.05")
_POLYMARKET_CRYPTO_V3_OTHER_RATE: Final = Decimal("0.01")
_POLYMARKET_CRYPTO_V3_EXPONENT: Final = Decimal("1")
_POLYMARKET_CRYPTO_V2_RATE: Final = Decimal("0.072")
_POLYMARKET_CRYPTO_V2_EXPONENT: Final = Decimal("1")
_POLYMARKET_CRYPTO_V1_RATE: Final = Decimal("0.25")
_POLYMARKET_CRYPTO_V1_EXPONENT: Final = Decimal("2")
_SUPPORTED_FEE_TYPES: Final = frozenset({"dynamic", "bps", "crypto", "taker_only"})


def parse_fee_rate(
    raw: object,
    *,
    condition_id: str,
    token_id: str,
    expected_token_id: str,
    recv_ts: datetime,
    normalized_ts: datetime,
    recv_monotonic_ns: int,
    dynamic_crypto_curve: bool = False,
    market_category: str = "crypto",
    effective_at: datetime | None = None,
    asset: Asset | None = None,
    horizon: Horizon | None = None,
) -> FeeSchedule:
    """Parse the public CLOB token fee-rate payload with effective-date curve awareness.

    Polymarket crypto taker fee regimes (zero maker fee):
    - Effective 2026-11-20T23:59:00Z (V3):
      - BTC 5m / 15m up/down markets: ``fee = shares * 0.05 * p * (1 - p)`` (``exponent=1``)
      - All other crypto markets (ETH/SOL/XRP 5m/15m/1h and BTC 1h):
        ``fee = shares * 0.01 * p * (1 - p)`` (``exponent=1``)
      - Fails closed if ``asset`` or ``horizon`` is omitted when using default V3 crypto curve.
    - 2026-04-28T11:00:00Z to 2026-11-20T23:59:00Z (V2): ``rate=0.072, exponent=1``.
    - 2026-01-06T00:00:00Z to 2026-04-28T11:00:00Z (V1): ``rate=0.25, exponent=2``.

    Fails closed on partial dynamic schemas, unknown explicit fee types/modes,
    unsupported categories, or unexpected non-zero ``base_fee`` outside verified bounds.
    """

    if not token_id or token_id != token_id.strip():
        raise MarketDataSchemaError("token_id must be a non-empty trimmed string")
    if token_id != expected_token_id:
        raise MarketDataSchemaError("fee-rate token identity mismatch")
    payload = require_object(raw)
    base_fee = payload.get("base_fee")
    if base_fee is None:
        raise MarketDataSchemaError("fee-rate payload requires base_fee")
    for mode_key in ("fee_type", "fee_mode"):
        raw_mode = payload.get(mode_key)
        if raw_mode is not None and (
            not isinstance(raw_mode, str) or raw_mode.strip().lower() not in _SUPPORTED_FEE_TYPES
        ):
            raise MarketDataSchemaError(f"unsupported Polymarket {mode_key}: {raw_mode!r}")
    taker_base_bps = _fee_rate_bps(base_fee)
    explicit_rate, explicit_exponent = _optional_dynamic_params(payload)
    as_of = effective_at if effective_at is not None else recv_ts
    effective_from: datetime | None = None
    if explicit_rate is not None and explicit_exponent is not None:
        rate: Decimal | None = explicit_rate
        exponent: Decimal | None = explicit_exponent
        taker_fee_mode = "dynamic"
        schedule_version = "polymarket-clob-explicit-dynamic"
    elif taker_base_bps == Decimal("0"):
        rate = None
        exponent = None
        taker_fee_mode = "bps"
        schedule_version = "polymarket-fee-free"
    elif dynamic_crypto_curve:
        if market_category.strip().lower() != "crypto":
            raise MarketDataSchemaError(
                f"unsupported market_category for crypto dynamic fee curve: {market_category!r}"
            )
        if taker_base_bps > Decimal("1000"):
            raise MarketDataSchemaError(
                f"unexpected base_fee {taker_base_bps} outside verified Polymarket crypto range"
            )
        if as_of >= POLYMARKET_CLOB_V3_FEE_EFFECTIVE_AT:
            if asset is None or horizon is None:
                raise MarketDataSchemaError(
                    "asset and horizon are required for Polymarket post-2026-11-20 crypto fee curve"
                )
            if asset is Asset.BTC and horizon in {Horizon.FIVE_MINUTES, Horizon.FIFTEEN_MINUTES}:
                rate = _POLYMARKET_CRYPTO_V3_BTC_SHORT_RATE
                schedule_version = "polymarket-clob-v3-crypto-btc-short-2026-11-20"
            else:
                rate = _POLYMARKET_CRYPTO_V3_OTHER_RATE
                schedule_version = "polymarket-clob-v3-crypto-other-2026-11-20"
            exponent = _POLYMARKET_CRYPTO_V3_EXPONENT
            effective_from = POLYMARKET_CLOB_V3_FEE_EFFECTIVE_AT
        elif as_of >= POLYMARKET_CLOB_V2_FEE_EFFECTIVE_AT:
            rate = _POLYMARKET_CRYPTO_V2_RATE
            exponent = _POLYMARKET_CRYPTO_V2_EXPONENT
            schedule_version = "polymarket-clob-v2-crypto-2026-04-28"
            effective_from = POLYMARKET_CLOB_V2_FEE_EFFECTIVE_AT
        else:
            rate = _POLYMARKET_CRYPTO_V1_RATE
            exponent = _POLYMARKET_CRYPTO_V1_EXPONENT
            schedule_version = "polymarket-clob-v1-crypto-2026-01-06"
            effective_from = POLYMARKET_CLOB_V1_FEE_EFFECTIVE_AT
        taker_fee_mode = "dynamic"
    else:
        rate = None
        exponent = None
        taker_fee_mode = "bps"
        schedule_version = "polymarket-clob-bps"
    return FeeSchedule(
        condition_id=condition_id,
        maker_base_bps=Decimal("0"),
        taker_base_bps=taker_base_bps,
        rate=rate,
        exponent=exponent,
        lineage=EventLineage(
            source=DataSource.POLYMARKET_CLOB,
            source_ts=None,
            recv_ts=recv_ts,
            normalized_ts=normalized_ts,
            recv_monotonic_ns=recv_monotonic_ns,
        ),
        taker_fee_mode=taker_fee_mode,
        schedule_version=schedule_version,
        market_category=market_category.strip().lower() or "crypto",
        effective_from=effective_from,
    )


def _optional_dynamic_params(payload: JsonObject) -> tuple[Decimal | None, Decimal | None]:
    raw_rate = payload.get("rate")
    raw_exp = payload.get("exponent")
    if raw_rate is None and raw_exp is None:
        fd = payload.get("fd")
        if fd is not None:
            if not isinstance(fd, dict):
                raise MarketDataSchemaError("fee-rate fd payload must be a JSON object")
            raw_rate = fd.get("r")
            raw_exp = fd.get("e")
    if raw_rate is None and raw_exp is None:
        return None, None
    if raw_rate is None or raw_exp is None:
        raise MarketDataSchemaError("fee-rate dynamic parameters are incomplete")
    try:
        rate = Decimal(str(raw_rate))
        exponent = Decimal(str(raw_exp))
    except (InvalidOperation, ValueError) as exc:
        raise MarketDataSchemaError("fee-rate dynamic parameters are invalid") from exc
    if not rate.is_finite() or not exponent.is_finite() or rate < 0 or exponent < 0:
        raise MarketDataSchemaError("fee-rate dynamic parameters must be non-negative finite")
    return rate, exponent


def parse_market_resolved(
    raw: object,
    *,
    recv_ts: datetime,
    normalized_ts: datetime,
    recv_monotonic_ns: int,
) -> PolymarketResolutionEvent:
    """Parse the documented public market-channel resolution event."""

    payload = require_object(raw)
    if require_str(payload, "event_type") != "market_resolved":
        raise MarketDataSchemaError("unexpected Polymarket lifecycle event")
    return PolymarketResolutionEvent(
        market_id=require_str(payload, "id"),
        condition_id=require_str(payload, "market"),
        winning_token_id=require_str(payload, "winning_asset_id"),
        winning_outcome=require_str(payload, "winning_outcome"),
        lineage=EventLineage(
            source=DataSource.POLYMARKET_CLOB,
            source_ts=utc_from_milliseconds(require_int(payload, "timestamp")),
            recv_ts=recv_ts,
            normalized_ts=normalized_ts,
            recv_monotonic_ns=recv_monotonic_ns,
        ),
    )


def _array_field(payload: JsonObject, key: str) -> tuple[object, ...]:
    value = payload.get(key)
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError as exc:
            raise MarketDataSchemaError(f"{key} must contain a JSON array") from exc
    return tuple(require_sequence(value, key))


def _levels(value: object, name: str, *, reverse: bool) -> tuple[PolymarketLevel, ...]:
    levels = require_sequence(value, name)
    parsed: list[PolymarketLevel] = []
    for index, raw_level in enumerate(levels):
        level = require_object(raw_level, f"{name}[{index}]")
        parsed.append(
            PolymarketLevel(
                price=require_decimal(level, "price"),
                quantity=require_decimal(level, "size"),
            )
        )
    return tuple(sorted(parsed, key=lambda item: item.price, reverse=reverse))


def _optional_decimal(payload: JsonObject, key: str) -> Decimal | None:
    value = payload.get(key)
    if value is None:
        return None
    try:
        parsed = Decimal(str(value))
    except InvalidOperation as exc:
        raise MarketDataSchemaError(f"fee.{key} must be decimal-compatible") from exc
    if not parsed.is_finite():
        raise MarketDataSchemaError(f"fee.{key} must be finite")
    return parsed


def _fee_rate_bps(value: object) -> Decimal:
    if isinstance(value, bool):
        raise MarketDataSchemaError("fee-rate base_fee must be an integer")
    try:
        parsed = Decimal(str(value))
    except InvalidOperation as exc:
        raise MarketDataSchemaError("fee-rate base_fee must be decimal-compatible") from exc
    if not parsed.is_finite():
        raise MarketDataSchemaError("fee-rate base_fee must be finite")
    if parsed < Decimal("0"):
        raise MarketDataSchemaError("fee-rate base_fee must be non-negative")
    if parsed != parsed.to_integral_value():
        raise MarketDataSchemaError("fee-rate base_fee must be an integer")
    return parsed
