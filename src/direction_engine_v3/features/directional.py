"""External-only directional feature construction."""

import math
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Final

from direction_engine_v3.domain import (
    FeatureValue,
    FeatureVector,
    Horizon,
    Market,
    OfficialReference,
    ProxyReference,
)
from direction_engine_v3.domain._validation import require_decimal, require_text, require_utc
from direction_engine_v3.market_data import HORIZON_DURATIONS, PriceToBeatRecord

DIRECTIONAL_FEATURE_SCHEMA_V1: Final = "v3.15.3-directional-official-ptb"
DIRECTIONAL_FEATURE_SCHEMA_V2: Final = "v3.16.0-directional-5m-v2"

_ZERO = Decimal("0")
_ONE = Decimal("1")
_TWAP_WINDOW_SECONDS = 60.0
_MAX_ABS_Z_SCORE = 8.0
_SQRT_2 = math.sqrt(2.0)


@dataclass(frozen=True, slots=True)
class ExternalDirectionalSnapshot:
    """Required non-Polymarket predictors at one event-time boundary."""

    current_reference: OfficialReference | ProxyReference
    short_return: Decimal
    medium_return: Decimal
    momentum: Decimal
    realized_volatility: Decimal
    volatility_acceleration: Decimal
    spot_perp_basis: Decimal
    external_book_imbalance: Decimal
    microprice_distance: Decimal
    trade_imbalance: Decimal
    signal_stability: Decimal
    flip_rate: Decimal
    regime_score: Decimal
    source: str
    source_ts: datetime
    return_10s: Decimal | None = None
    return_30s: Decimal | None = None
    return_60s: Decimal | None = None
    realized_vol_per_sqrt_sec: Decimal | None = None
    trade_imbalance_30s: Decimal | None = None
    book_imbalance_l5: Decimal | None = None
    btc_lead_return_30s: Decimal | None = None
    real_spot_perp_basis: Decimal | None = None
    reference_history_source_ts: datetime | None = None
    book_source_ts: datetime | None = None
    trade_source_ts: datetime | None = None
    l5_source_ts: datetime | None = None
    perpetual_source_ts: datetime | None = None
    btc_lead_source_ts: datetime | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.current_reference, (OfficialReference, ProxyReference)):
            raise TypeError("current_reference must be an official or proxy reference")
        for name in (
            "short_return",
            "medium_return",
            "momentum",
            "realized_volatility",
            "volatility_acceleration",
            "spot_perp_basis",
            "external_book_imbalance",
            "microprice_distance",
            "trade_imbalance",
            "signal_stability",
            "flip_rate",
            "regime_score",
        ):
            require_decimal(name, getattr(self, name))
        for opt_name in (
            "return_10s",
            "return_30s",
            "return_60s",
            "realized_vol_per_sqrt_sec",
            "trade_imbalance_30s",
            "book_imbalance_l5",
            "btc_lead_return_30s",
            "real_spot_perp_basis",
        ):
            opt_val = getattr(self, opt_name)
            if opt_val is not None:
                require_decimal(opt_name, opt_val)
        for ts_name in (
            "reference_history_source_ts",
            "book_source_ts",
            "trade_source_ts",
            "l5_source_ts",
            "perpetual_source_ts",
            "btc_lead_source_ts",
        ):
            ts_val = getattr(self, ts_name)
            if ts_val is not None:
                require_utc(ts_name, ts_val)
        if self.realized_volatility < _ZERO:
            raise ValueError("realized_volatility must be non-negative")
        if (
            self.realized_vol_per_sqrt_sec is not None
            and self.realized_vol_per_sqrt_sec < _ZERO
        ):
            raise ValueError("realized_vol_per_sqrt_sec must be non-negative")
        if not _ZERO <= self.signal_stability <= _ONE:
            raise ValueError("signal_stability must be between zero and one")
        if not _ZERO <= self.flip_rate <= _ONE:
            raise ValueError("flip_rate must be between zero and one")
        require_text("source", self.source)
        require_utc("source_ts", self.source_ts)


def build_directional_features(
    market: Market,
    price_to_beat: PriceToBeatRecord,
    snapshot: ExternalDirectionalSnapshot,
    *,
    generated_at: datetime,
    feature_set_version: str,
    official_reference: OfficialReference | None = None,
    btc_lead_return_30s: Decimal | None = None,
) -> FeatureVector:
    """Build a complete external feature vector without CLOB price inputs."""

    require_utc("generated_at", generated_at)
    require_text("feature_set_version", feature_set_version)
    if price_to_beat.reference.market_id != market.market_id:
        raise ValueError("price-to-beat market identity mismatch")
    if price_to_beat.condition_id != market.condition_id:
        raise ValueError("price-to-beat condition identity mismatch")
    reference = snapshot.current_reference
    if reference.market_id != market.market_id or reference.asset is not market.asset:
        raise ValueError("current reference identity mismatch")
    if (
        snapshot.source_ts > generated_at
        or reference.source_ts > generated_at
        or reference.recv_ts > generated_at
    ):
        raise ValueError("external feature data cannot come from the future")
    for comp_ts in (
        snapshot.reference_history_source_ts,
        snapshot.book_source_ts,
        snapshot.trade_source_ts,
        snapshot.l5_source_ts,
        snapshot.perpetual_source_ts,
        snapshot.btc_lead_source_ts,
    ):
        if comp_ts is not None and comp_ts > generated_at:
            raise ValueError("external feature component cannot come from the future")
    if official_reference is not None:
        if not isinstance(official_reference, OfficialReference):
            raise TypeError("official_reference must be an OfficialReference")
        if (
            official_reference.market_id != market.market_id
            or official_reference.asset is not market.asset
        ):
            raise ValueError("official reference identity mismatch")
        if (
            official_reference.source_ts > generated_at
            or official_reference.recv_ts > generated_at
        ):
            raise ValueError("official reference cannot come from the future")
    if btc_lead_return_30s is not None:
        require_decimal("btc_lead_return_30s", btc_lead_return_30s)
    tte = market.window_end - generated_at
    tte_seconds = tte.total_seconds()
    if tte_seconds <= 0 or generated_at < market.window_start:
        raise ValueError("feature generation requires an active canonical market")
    horizon = HORIZON_DURATIONS[market.horizon]
    ref_ts = reference.source_ts
    hist_ts = snapshot.reference_history_source_ts or snapshot.source_ts
    book_ts = snapshot.book_source_ts or snapshot.source_ts
    trade_ts = snapshot.trade_source_ts or snapshot.source_ts
    l5_ts = snapshot.l5_source_ts or book_ts
    perp_ts = (
        max(snapshot.perpetual_source_ts, book_ts)
        if snapshot.perpetual_source_ts is not None
        else snapshot.source_ts
    )
    btc_ts = snapshot.btc_lead_source_ts or snapshot.source_ts
    ptb_distance = (reference.value - price_to_beat.value) / price_to_beat.value
    values: list[tuple[str, Decimal, str, datetime]] = [
        ("ptb_normalized_distance", ptb_distance, snapshot.source, ref_ts),
        ("tte_fraction", Decimal(str(tte / horizon)), snapshot.source, snapshot.source_ts),
        ("short_return", snapshot.short_return, snapshot.source, hist_ts),
        ("medium_return", snapshot.medium_return, snapshot.source, hist_ts),
        ("momentum", snapshot.momentum, snapshot.source, hist_ts),
        ("realized_volatility", snapshot.realized_volatility, snapshot.source, hist_ts),
        ("volatility_acceleration", snapshot.volatility_acceleration, snapshot.source, hist_ts),
        ("spot_perp_basis", snapshot.spot_perp_basis, snapshot.source, snapshot.source_ts),
        ("external_book_imbalance", snapshot.external_book_imbalance, snapshot.source, book_ts),
        ("microprice_distance", snapshot.microprice_distance, snapshot.source, book_ts),
        ("trade_imbalance", snapshot.trade_imbalance, snapshot.source, trade_ts),
        ("signal_stability", snapshot.signal_stability, snapshot.source, hist_ts),
        ("flip_rate", snapshot.flip_rate, snapshot.source, hist_ts),
        ("regime_score", snapshot.regime_score, snapshot.source, hist_ts),
    ]

    if feature_set_version == DIRECTIONAL_FEATURE_SCHEMA_V2:
        log_moneyness = _log_ratio(reference.value, price_to_beat.value)
        values.append(("log_moneyness", log_moneyness, snapshot.source, ref_ts))
        twap_lock = _twap_lock_fraction(market.horizon, tte_seconds)
        values.append(("twap_lock_fraction", twap_lock, snapshot.source, snapshot.source_ts))
        if official_reference is not None:
            official_ptb_distance = (
                official_reference.value - price_to_beat.value
            ) / price_to_beat.value
            spot_vs_twap_basis = (
                reference.value - official_reference.value
            ) / official_reference.value
            values.append(
                (
                    "official_ptb_distance",
                    official_ptb_distance,
                    official_reference.source,
                    official_reference.source_ts,
                )
            )
            values.append(
                (
                    "spot_vs_twap_basis",
                    spot_vs_twap_basis,
                    snapshot.source,
                    max(ref_ts, official_reference.source_ts),
                )
            )
        vol_scaled = _vol_scaled_distance(
            log_moneyness,
            snapshot.realized_vol_per_sqrt_sec,
            tte_seconds=tte_seconds,
        )
        if vol_scaled is not None:
            fair_prob = _normal_cdf(vol_scaled)
            vol_ts = max(ref_ts, hist_ts)
            values.append(("vol_scaled_distance", vol_scaled, snapshot.source, vol_ts))
            values.append(("binary_fair_prob_normal", fair_prob, snapshot.source, vol_ts))
        effective_btc_lead = (
            btc_lead_return_30s
            if btc_lead_return_30s is not None
            else snapshot.btc_lead_return_30s
        )
        optional_v2: tuple[tuple[str, Decimal | None, datetime], ...] = (
            ("return_10s", snapshot.return_10s, hist_ts),
            ("return_30s", snapshot.return_30s, hist_ts),
            ("return_60s", snapshot.return_60s, hist_ts),
            ("realized_vol_per_sqrt_sec", snapshot.realized_vol_per_sqrt_sec, hist_ts),
            ("trade_imbalance_30s", snapshot.trade_imbalance_30s, trade_ts),
            ("book_imbalance_l5", snapshot.book_imbalance_l5, l5_ts),
            ("btc_lead_return_30s", effective_btc_lead, btc_ts),
            ("real_spot_perp_basis", snapshot.real_spot_perp_basis, perp_ts),
        )
        for name, opt_value, feat_ts in optional_v2:
            if opt_value is not None:
                values.append((name, opt_value, snapshot.source, feat_ts))

    features = tuple(
        FeatureValue(name=name, value=value, source=source, source_ts=source_ts)
        for name, value, source, source_ts in values
    )
    return FeatureVector(
        market_id=market.market_id,
        asset=market.asset,
        horizon=market.horizon,
        feature_set_version=feature_set_version,
        features=features,
        generated_at=generated_at,
    )


def _log_ratio(numerator: Decimal, denominator: Decimal) -> Decimal:
    ratio = float(numerator) / float(denominator)
    if ratio <= 0.0 or not math.isfinite(ratio):
        raise ValueError("price ratio must be positive and finite")
    return Decimal(f"{math.log(ratio):.10f}")


def _twap_lock_fraction(horizon: Horizon, tte_seconds: float) -> Decimal:
    if horizon is Horizon.ONE_HOUR:
        return _ZERO
    locked = max(0.0, min(1.0, (_TWAP_WINDOW_SECONDS - tte_seconds) / _TWAP_WINDOW_SECONDS))
    return Decimal(f"{locked:.6f}")


def _vol_scaled_distance(
    log_moneyness: Decimal,
    sigma_per_sqrt_sec: Decimal | None,
    *,
    tte_seconds: float,
) -> Decimal | None:
    if sigma_per_sqrt_sec is None or sigma_per_sqrt_sec <= _ZERO:
        return None
    denom = float(sigma_per_sqrt_sec) * math.sqrt(tte_seconds)
    if denom <= 0.0 or not math.isfinite(denom):
        return None
    z = float(log_moneyness) / denom
    if not math.isfinite(z):
        return None
    clipped = max(-_MAX_ABS_Z_SCORE, min(_MAX_ABS_Z_SCORE, z))
    return Decimal(f"{clipped:.8f}")


def _normal_cdf(z_score: Decimal) -> Decimal:
    prob = 0.5 * (1.0 + math.erf(float(z_score) / _SQRT_2))
    clamped = max(1e-6, min(1.0 - 1e-6, prob))
    return Decimal(f"{clamped:.8f}")
