"""Bounded external temporal state for Directional Edge features."""

import math
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from itertools import pairwise

from direction_engine_v3.domain import Asset, OfficialReference, ProxyReference
from direction_engine_v3.domain._validation import require_decimal, require_utc
from direction_engine_v3.features.directional import ExternalDirectionalSnapshot
from direction_engine_v3.market_data import CryptoTopOfBook, CryptoTrade

_ZERO = Decimal("0")
_ONE = Decimal("1")
_MAX_REFERENCE_HISTORY = 1024
_MAX_BOOK_HISTORY = 1024
_MAX_TRADE_HISTORY = 4096


@dataclass(frozen=True, slots=True)
class TemporalFeatureResult:
    snapshot: ExternalDirectionalSnapshot | None
    reason: str
    diagnostics: dict[str, object]


class ExternalTemporalState:
    """Per-asset bounded history; uses event timestamps and never fabricates values."""

    def __init__(
        self,
        *,
        max_age: timedelta,
        minimum_points: int = 3,
        minimum_span: timedelta = timedelta(seconds=1),
        deduplicate_source_identities: bool = False,
    ) -> None:
        if max_age <= timedelta(0):
            raise ValueError("max_age must be positive")
        if minimum_points < 2:
            raise ValueError("minimum_points must be at least two")
        if minimum_span < timedelta(0) or minimum_span > max_age:
            raise ValueError("minimum_span must be non-negative and not exceed max_age")
        self._max_age = max_age
        self._minimum_points = minimum_points
        self._minimum_span = minimum_span
        self._deduplicate_source_identities = deduplicate_source_identities
        self._references: dict[Asset, deque[OfficialReference | ProxyReference]] = {}
        self._books: dict[Asset, deque[CryptoTopOfBook]] = {}
        self._trades: dict[Asset, deque[CryptoTrade]] = {}
        # Store bounded histories of (source_ts, recv_ts, value) so future entries never shadow
        # eligible <= observed_at entries.
        self._l5_imbalance: dict[Asset, deque[tuple[datetime, datetime, Decimal]]] = {}
        self._perpetual_price: dict[Asset, deque[tuple[datetime, datetime, Decimal]]] = {}
        self._dedup_skips: dict[Asset, dict[str, int]] = {}
        self._identity_conflicts: dict[Asset, dict[str, int]] = {}

    def add_reference(self, reference: OfficialReference | ProxyReference) -> None:
        queue = self._references.setdefault(
            reference.asset, deque(maxlen=_MAX_REFERENCE_HISTORY)
        )
        if self._deduplicate_source_identities:
            identity = _reference_identity(reference)
            conflict_key = _reference_conflict_key(reference)
            for item in queue:
                if _reference_identity(item) == identity:
                    self._record_dedup_skip(reference.asset, "reference")
                    return
                if _reference_conflict_key(item) == conflict_key:
                    self._record_identity_conflict(reference.asset, "reference")
                    return
        queue.append(reference)

    def add_book(
        self,
        book: CryptoTopOfBook,
        *,
        book_imbalance_l5: Decimal | None = None,
    ) -> None:
        queue = self._books.setdefault(book.asset, deque(maxlen=_MAX_BOOK_HISTORY))
        if book_imbalance_l5 is not None:
            require_decimal("book_imbalance_l5", book_imbalance_l5, minimum=-_ONE, maximum=_ONE)
            book_ts = book.lineage.source_ts or book.lineage.recv_ts
            l5_q = self._l5_imbalance.setdefault(book.asset, deque(maxlen=_MAX_BOOK_HISTORY))
            l5_q.append((book_ts, book.lineage.recv_ts, book_imbalance_l5))
        if self._deduplicate_source_identities:
            identity = _book_identity(book)
            for item in queue:
                if _book_identity(item) != identity:
                    continue
                if _book_payload(item) != _book_payload(book):
                    self._record_identity_conflict(book.asset, "book")
                else:
                    self._record_dedup_skip(book.asset, "book")
                return
        queue.append(book)

    def add_trade(self, trade: CryptoTrade) -> None:
        queue = self._trades.setdefault(trade.asset, deque(maxlen=_MAX_TRADE_HISTORY))
        if self._deduplicate_source_identities:
            identity = _trade_identity(trade)
            if any(_trade_identity(item) == identity for item in queue):
                self._record_dedup_skip(trade.asset, "trade")
                return
        queue.append(trade)

    def add_perpetual_price(
        self,
        asset: Asset,
        price: Decimal,
        *,
        source_ts: datetime,
        recv_ts: datetime | None = None,
    ) -> None:
        require_decimal("price", price, minimum=_ZERO, minimum_exclusive=True)
        require_utc("source_ts", source_ts)
        effective_recv = recv_ts if recv_ts is not None else source_ts
        require_utc("recv_ts", effective_recv)
        perp_q = self._perpetual_price.setdefault(asset, deque(maxlen=_MAX_REFERENCE_HISTORY))
        perp_q.append((source_ts, effective_recv, price))

    def add_perpetual_trade(self, trade: CryptoTrade) -> None:
        source_ts = trade.lineage.source_ts or trade.lineage.recv_ts
        self.add_perpetual_price(
            trade.asset,
            trade.price,
            source_ts=source_ts,
            recv_ts=trade.lineage.recv_ts,
        )

    def latest_book(self, asset: Asset) -> CryptoTopOfBook | None:
        queue = self._books.get(asset)
        return queue[-1] if queue else None

    def latest_reference(self, asset: Asset) -> OfficialReference | ProxyReference | None:
        queue = self._references.get(asset)
        return queue[-1] if queue else None

    def btc_lead_return_30s(self, *, observed_at: datetime) -> Decimal | None:
        ret, _ = self._btc_lead_return_30s_with_ts(observed_at=observed_at)
        return ret

    def _btc_lead_return_30s_with_ts(
        self, *, observed_at: datetime
    ) -> tuple[Decimal | None, datetime | None]:
        require_utc("observed_at", observed_at)
        self._prune(Asset.BTC, observed_at)
        btc_refs = _eligible_references(
            tuple(self._references.get(Asset.BTC, ())),
            observed_at=observed_at,
            max_age=self._max_age,
        )
        if len(btc_refs) < 2:
            return None, None
        ret = _windowed_log_return(btc_refs, window=timedelta(seconds=30))
        if ret is None:
            return None, None
        return ret, btc_refs[-1].source_ts

    def build_snapshot(
        self,
        *,
        asset: Asset,
        current_reference: OfficialReference | ProxyReference,
        observed_at: datetime,
    ) -> TemporalFeatureResult:
        require_utc("observed_at", observed_at)
        self._prune(asset, observed_at)
        raw_references = tuple(self._references.get(asset, ()))
        raw_books = tuple(self._books.get(asset, ()))
        raw_trades = tuple(self._trades.get(asset, ()))
        if current_reference.source_ts > observed_at or current_reference.recv_ts > observed_at:
            return TemporalFeatureResult(None, "FEATURE_SOURCE_IN_FUTURE", self._diagnostics(asset))
        if observed_at - current_reference.source_ts > self._max_age:
            return TemporalFeatureResult(None, "EXTERNAL_REFERENCE_STALE", self._diagnostics(asset))

        # Strictly exclude any history entries with source_ts > observed_at or recv_ts > observed_at
        references = _eligible_references(
            raw_references, observed_at=observed_at, max_age=self._max_age
        )
        books = _eligible_books(raw_books, observed_at=observed_at, max_age=self._max_age)
        trades = _eligible_trades(raw_trades, observed_at=observed_at, max_age=self._max_age)
        future_ref_excluded = sum(
            1
            for item in raw_references
            if item.source_ts > observed_at or item.recv_ts > observed_at
        )
        future_book_excluded = sum(
            1
            for item in raw_books
            if (item.lineage.source_ts or item.lineage.recv_ts) > observed_at
            or item.lineage.recv_ts > observed_at
        )
        future_trade_excluded = sum(
            1
            for item in raw_trades
            if (item.lineage.source_ts or item.lineage.recv_ts) > observed_at
            or item.lineage.recv_ts > observed_at
        )

        if len(references) < self._minimum_points:
            return TemporalFeatureResult(None, "FEATURE_HISTORY_WARMING", self._diagnostics(asset))
        reference_span = references[-1].source_ts - references[0].source_ts
        if reference_span < self._minimum_span:
            diag = self._diagnostics(asset)
            diag["reference_span_seconds"] = reference_span.total_seconds()
            diag["minimum_span_seconds"] = self._minimum_span.total_seconds()
            return TemporalFeatureResult(None, "FEATURE_HISTORY_WARMING", diag)
        if not books:
            if raw_books and future_book_excluded == len(raw_books):
                return TemporalFeatureResult(
                    None, "EXTERNAL_BOOK_FUTURE", self._diagnostics(asset)
                )
            return TemporalFeatureResult(None, "EXTERNAL_BOOK_STALE", self._diagnostics(asset))
        if not trades:
            return TemporalFeatureResult(
                None, "EXTERNAL_TRADE_FLOW_STALE", self._diagnostics(asset)
            )

        prices = tuple(item.value for item in references)
        short_return = _return(prices[-2], prices[-1])
        medium_return = _return(prices[0], prices[-1])
        momentum = (
            short_return - _return(prices[-3], prices[-2])
            if len(prices) >= 3
            else short_return
        )
        returns = tuple(_return(left, right) for left, right in pairwise(prices))
        realized_volatility = _mean_abs(returns)
        volatility_acceleration = (
            abs(returns[-1]) - _mean_abs(returns[:-1]) if len(returns) > 1 else _ZERO
        )

        latest_book = books[-1]
        book_source_ts = latest_book.lineage.source_ts or latest_book.lineage.recv_ts
        spread_mid = (latest_book.bid_price + latest_book.ask_price) / Decimal("2")
        depth_total = latest_book.bid_quantity + latest_book.ask_quantity
        if depth_total <= _ZERO:
            return TemporalFeatureResult(None, "EXTERNAL_BOOK_STALE", self._diagnostics(asset))
        book_imbalance = (latest_book.bid_quantity - latest_book.ask_quantity) / depth_total
        microprice = (
            latest_book.ask_price * latest_book.bid_quantity
            + latest_book.bid_price * latest_book.ask_quantity
        ) / depth_total
        microprice_distance = (microprice - spread_mid) / spread_mid

        signed_volume = sum(
            (-trade.quantity if trade.buyer_is_maker else trade.quantity) for trade in trades
        )
        total_volume = sum((trade.quantity for trade in trades), _ZERO)
        if total_volume <= _ZERO:
            return TemporalFeatureResult(
                None, "EXTERNAL_TRADE_FLOW_STALE", self._diagnostics(asset)
            )
        trade_imbalance = signed_volume / total_volume
        latest_trade_ts = max(
            trade.lineage.source_ts or trade.lineage.recv_ts for trade in trades
        )

        signs = [item > _ZERO for item in returns if item != _ZERO]
        flips = sum(1 for left, right in pairwise(signs) if left != right)
        flip_rate = Decimal(flips) / Decimal(max(len(signs) - 1, 1))
        signal_stability = _ONE - min(_ONE, flip_rate)
        regime_score = min(_ONE, realized_volatility * Decimal("100"))

        return_10s = _windowed_log_return(references, window=timedelta(seconds=10))
        return_30s = _windowed_log_return(references, window=timedelta(seconds=30))
        return_60s = _windowed_log_return(references, window=timedelta(seconds=60))
        sigma_per_sqrt_sec = _realized_vol_per_sqrt_sec(references)
        trade_imbalance_30s = _windowed_trade_imbalance(
            trades, observed_at=observed_at, window=timedelta(seconds=30)
        )
        l5_entry = _latest_eligible_scalar(
            tuple(self._l5_imbalance.get(asset, ())),
            observed_at=observed_at,
            max_age=self._max_age,
        )
        book_imbalance_l5 = l5_entry[2] if l5_entry is not None else None
        l5_source_ts = l5_entry[0] if l5_entry is not None else None

        perp_entry = _latest_eligible_scalar(
            tuple(self._perpetual_price.get(asset, ())),
            observed_at=observed_at,
            max_age=self._max_age,
        )
        real_spot_perp_basis = (
            (perp_entry[2] - spread_mid) / spread_mid
            if perp_entry is not None and spread_mid > _ZERO
            else None
        )
        perp_source_ts = perp_entry[0] if perp_entry is not None and spread_mid > _ZERO else None

        if asset is Asset.BTC:
            btc_lead_30s = return_30s
            btc_lead_source_ts = references[-1].source_ts if return_30s is not None else None
        else:
            btc_lead_30s, btc_lead_source_ts = self._btc_lead_return_30s_with_ts(
                observed_at=observed_at
            )

        hist_source_ts = references[-1].source_ts
        used_timestamps = [
            current_reference.source_ts,
            hist_source_ts,
            book_source_ts,
            latest_trade_ts,
        ]
        for opt_ts in (l5_source_ts, perp_source_ts, btc_lead_source_ts):
            if opt_ts is not None:
                used_timestamps.append(opt_ts)
        snapshot_source_ts = max(used_timestamps)

        diagnostics = self._diagnostics(
            asset,
            returns=returns,
            signs=tuple(signs),
            flip_count=flips,
        )
        diagnostics["perpetual_sample_present"] = real_spot_perp_basis is not None
        diagnostics["l5_imbalance_present"] = book_imbalance_l5 is not None
        diagnostics["reference_span_seconds"] = reference_span.total_seconds()
        diagnostics["minimum_span_seconds"] = self._minimum_span.total_seconds()
        diagnostics["window_coverage"] = {
            "10s": return_10s is not None,
            "30s": return_30s is not None,
            "60s": return_60s is not None,
            "vol_10s": sigma_per_sqrt_sec is not None,
            "btc_lead_30s": btc_lead_30s is not None,
        }
        diagnostics["future_entries_excluded"] = {
            "references": future_ref_excluded,
            "books": future_book_excluded,
            "trades": future_trade_excluded,
        }
        return TemporalFeatureResult(
            ExternalDirectionalSnapshot(
                current_reference=current_reference,
                short_return=short_return,
                medium_return=medium_return,
                momentum=momentum,
                realized_volatility=realized_volatility,
                volatility_acceleration=volatility_acceleration,
                spot_perp_basis=_ZERO,
                external_book_imbalance=book_imbalance,
                microprice_distance=microprice_distance,
                trade_imbalance=trade_imbalance,
                signal_stability=signal_stability,
                flip_rate=flip_rate,
                regime_score=regime_score,
                source="external-temporal-state-v1",
                source_ts=snapshot_source_ts,
                return_10s=return_10s,
                return_30s=return_30s,
                return_60s=return_60s,
                realized_vol_per_sqrt_sec=sigma_per_sqrt_sec,
                trade_imbalance_30s=trade_imbalance_30s,
                book_imbalance_l5=book_imbalance_l5,
                btc_lead_return_30s=btc_lead_30s,
                real_spot_perp_basis=real_spot_perp_basis,
                reference_history_source_ts=hist_source_ts,
                book_source_ts=book_source_ts,
                trade_source_ts=latest_trade_ts,
                l5_source_ts=l5_source_ts,
                perpetual_source_ts=perp_source_ts,
                btc_lead_source_ts=btc_lead_source_ts,
            ),
            "FEATURES_READY",
            diagnostics,
        )

    def _prune(self, asset: Asset, observed_at: datetime) -> None:
        for store in (self._references, self._books, self._trades):
            queue = store.get(asset)
            if queue is None:
                continue
            while queue:
                item = queue[0]
                if isinstance(item, OfficialReference | ProxyReference):
                    source_ts = item.source_ts
                else:
                    lineage = item.lineage
                    source_ts = lineage.source_ts or lineage.recv_ts
                if observed_at - source_ts <= self._max_age:
                    break
                queue.popleft()

    def _diagnostics(
        self,
        asset: Asset,
        *,
        returns: tuple[Decimal, ...] = (),
        signs: tuple[bool, ...] = (),
        flip_count: int = 0,
    ) -> dict[str, object]:
        references = tuple(self._references.get(asset, ()))
        books = tuple(self._books.get(asset, ()))
        trades = tuple(self._trades.get(asset, ()))
        reference_ts = tuple(item.source_ts for item in references)
        book_ts = tuple(item.lineage.source_ts or item.lineage.recv_ts for item in books)
        trade_ts = tuple(item.lineage.source_ts or item.lineage.recv_ts for item in trades)
        reference_identities = tuple(_reference_identity(item) for item in references)
        book_identities = tuple(_book_identity(item) for item in books)
        trade_identities = tuple(_trade_identity(item) for item in trades)
        dedup_skips = self._dedup_skips.get(asset, {})
        identity_conflicts = self._identity_conflicts.get(asset, {})
        return {
            "scope": "asset_level",
            "asset": asset.value,
            "temporal_semantics": "source_identity_dedup_diagnostic"
            if self._deduplicate_source_identities
            else "legacy_append_all",
            "dedup_policy": "source_identity_v1"
            if self._deduplicate_source_identities
            else "none_legacy_append_all",
            "dedup_cache_scope": "in_memory_ephemeral_per_process",
            "dedup_retention_policy": "bounded_by_temporal_max_age_prune_on_snapshot",
            "max_age_seconds": self._max_age.total_seconds(),
            "minimum_points": self._minimum_points,
            "minimum_span_seconds": self._minimum_span.total_seconds(),
            "near_duplicate_interval_seconds": 2,
            "reference_sample_count": len(references),
            "book_sample_count": len(books),
            "trade_sample_count": len(trades),
            "unique_reference_source_timestamp_count": len(set(reference_ts)),
            "unique_book_source_timestamp_count": len(set(book_ts)),
            "unique_trade_source_timestamp_count": len(set(trade_ts)),
            "unique_reference_source_identity_count": len(set(reference_identities)),
            "unique_book_source_identity_count": len(set(book_identities)),
            "unique_trade_source_identity_count": len(set(trade_identities)),
            "duplicate_reference_source_identity_count": (
                len(reference_identities) - len(set(reference_identities))
            ),
            "duplicate_book_source_identity_count": (
                len(book_identities) - len(set(book_identities))
            ),
            "duplicate_trade_source_identity_count": (
                len(trade_identities) - len(set(trade_identities))
            ),
            "dedup_reference_skip_count": int(dedup_skips.get("reference", 0)),
            "dedup_book_skip_count": int(dedup_skips.get("book", 0)),
            "dedup_trade_skip_count": int(dedup_skips.get("trade", 0)),
            "reference_identity_conflict_count": int(
                identity_conflicts.get("reference", 0)
            ),
            "book_identity_conflict_count": int(identity_conflicts.get("book", 0)),
            "near_duplicate_reference_count": _near_duplicate_count(reference_ts),
            "near_duplicate_book_count": _near_duplicate_count(book_ts),
            "near_duplicate_trade_count": _near_duplicate_count(trade_ts),
            "return_sample_count": len(returns),
            "return_count": len(returns),
            "nonzero_return_count": sum(1 for item in returns if item != _ZERO),
            "return_sign_count": len(signs),
            "positive_return_sign_count": sum(1 for item in signs if item),
            "negative_return_sign_count": sum(1 for item in signs if not item),
            "flip_count": flip_count,
            "flip_denominator": max(len(signs) - 1, 1),
        }

    def _record_dedup_skip(self, asset: Asset, kind: str) -> None:
        by_kind = self._dedup_skips.setdefault(asset, {})
        by_kind[kind] = int(by_kind.get(kind, 0)) + 1

    def _record_identity_conflict(self, asset: Asset, kind: str) -> None:
        by_kind = self._identity_conflicts.setdefault(asset, {})
        by_kind[kind] = int(by_kind.get(kind, 0)) + 1


def _eligible_references(
    references: tuple[OfficialReference | ProxyReference, ...],
    *,
    observed_at: datetime,
    max_age: timedelta,
) -> tuple[OfficialReference | ProxyReference, ...]:
    eligible = [
        item
        for item in references
        if item.source_ts <= observed_at
        and item.recv_ts <= observed_at
        and observed_at - item.source_ts <= max_age
    ]
    eligible.sort(key=lambda item: (item.source_ts, item.recv_ts))
    return tuple(eligible)


def _eligible_books(
    books: tuple[CryptoTopOfBook, ...],
    *,
    observed_at: datetime,
    max_age: timedelta,
) -> tuple[CryptoTopOfBook, ...]:
    eligible = [
        item
        for item in books
        if (item.lineage.source_ts or item.lineage.recv_ts) <= observed_at
        and item.lineage.recv_ts <= observed_at
        and observed_at - (item.lineage.source_ts or item.lineage.recv_ts) <= max_age
    ]
    eligible.sort(
        key=lambda item: (item.lineage.source_ts or item.lineage.recv_ts, item.lineage.recv_ts)
    )
    return tuple(eligible)


def _eligible_trades(
    trades: tuple[CryptoTrade, ...],
    *,
    observed_at: datetime,
    max_age: timedelta,
) -> tuple[CryptoTrade, ...]:
    eligible = [
        item
        for item in trades
        if (item.lineage.source_ts or item.lineage.recv_ts) <= observed_at
        and item.lineage.recv_ts <= observed_at
        and observed_at - (item.lineage.source_ts or item.lineage.recv_ts) <= max_age
    ]
    eligible.sort(
        key=lambda item: (item.lineage.source_ts or item.lineage.recv_ts, item.lineage.recv_ts)
    )
    return tuple(eligible)


def _latest_eligible_scalar(
    entries: tuple[tuple[datetime, datetime, Decimal], ...],
    *,
    observed_at: datetime,
    max_age: timedelta,
) -> tuple[datetime, datetime, Decimal] | None:
    eligible = [
        item
        for item in entries
        if item[0] <= observed_at
        and item[1] <= observed_at
        and observed_at - item[0] <= max_age
    ]
    if not eligible:
        return None
    return max(eligible, key=lambda item: (item[0], item[1]))


def _return(previous: Decimal, current: Decimal) -> Decimal:
    if previous <= _ZERO:
        raise ValueError("reference history contains non-positive value")
    return (current - previous) / previous


def _mean_abs(values: tuple[Decimal, ...]) -> Decimal:
    if not values:
        return _ZERO
    return sum((abs(item) for item in values), _ZERO) / Decimal(len(values))


def _near_duplicate_count(timestamps: tuple[datetime, ...]) -> int:
    ordered = tuple(sorted(timestamps))
    return sum(
        1
        for left, right in pairwise(ordered)
        if timedelta(0) <= right - left <= timedelta(seconds=2)
    )


def _reference_identity(
    reference: OfficialReference | ProxyReference,
) -> tuple[str, str, str, str, str]:
    return (
        str(reference.source),
        reference.asset.value,
        reference.source_ts.isoformat(),
        str(reference.value),
        reference.kind.value,
    )


def _reference_conflict_key(
    reference: OfficialReference | ProxyReference,
) -> tuple[str, str, str, str]:
    return (
        str(reference.source),
        reference.asset.value,
        reference.source_ts.isoformat(),
        reference.kind.value,
    )


def _book_identity(book: CryptoTopOfBook) -> tuple[str, str, int]:
    return (book.lineage.source.value, book.asset.value, book.update_id)


def _book_payload(book: CryptoTopOfBook) -> tuple[str, str, str, str]:
    return (
        str(book.bid_price),
        str(book.bid_quantity),
        str(book.ask_price),
        str(book.ask_quantity),
    )


def _trade_identity(trade: CryptoTrade) -> tuple[str, str, int]:
    return (trade.lineage.source.value, trade.asset.value, trade.trade_id)


def _windowed_log_return(
    references: tuple[OfficialReference | ProxyReference, ...],
    *,
    window: timedelta,
) -> Decimal | None:
    """Compute log-return over at least ``window`` seconds; never fabricate from shorter history."""

    if len(references) < 2:
        return None
    latest = references[-1]
    cutoff = latest.source_ts - window
    candidates = [item for item in references[:-1] if item.source_ts <= cutoff]
    if not candidates:
        return None
    anchor = candidates[-1]
    if anchor.source_ts >= latest.source_ts:
        return None
    if anchor.value <= _ZERO or latest.value <= _ZERO:
        return None
    ratio = float(latest.value) / float(anchor.value)
    if ratio <= 0.0 or not math.isfinite(ratio):
        return None
    return Decimal(f"{math.log(ratio):.10f}")


def _realized_vol_per_sqrt_sec(
    references: tuple[OfficialReference | ProxyReference, ...],
    *,
    minimum_span: timedelta = timedelta(seconds=10),
) -> Decimal | None:
    """Estimate time-normalized realized volatility per sqrt(second) once span >= minimum_span."""

    if len(references) < 2:
        return None
    sum_sq_log_ret = 0.0
    total_dt = 0.0
    for left, right in pairwise(references):
        dt = (right.source_ts - left.source_ts).total_seconds()
        if dt <= 0.0:
            continue
        if left.value <= _ZERO or right.value <= _ZERO:
            continue
        ratio = float(right.value) / float(left.value)
        if ratio <= 0.0 or not math.isfinite(ratio):
            continue
        log_ret = math.log(ratio)
        sum_sq_log_ret += log_ret * log_ret
        total_dt += dt
    if total_dt < minimum_span.total_seconds() or total_dt <= 0.0 or not math.isfinite(
        sum_sq_log_ret
    ):
        return None
    sigma = math.sqrt(sum_sq_log_ret / total_dt)
    if not math.isfinite(sigma):
        return None
    return Decimal(f"{sigma:.10f}")


def _windowed_trade_imbalance(
    trades: tuple[CryptoTrade, ...],
    *,
    observed_at: datetime,
    window: timedelta,
) -> Decimal | None:
    cutoff = observed_at - window
    signed = _ZERO
    total = _ZERO
    for trade in trades:
        ts = trade.lineage.source_ts or trade.lineage.recv_ts
        if ts < cutoff or ts > observed_at or trade.lineage.recv_ts > observed_at:
            continue
        signed += -trade.quantity if trade.buyer_is_maker else trade.quantity
        total += trade.quantity
    if total <= _ZERO:
        return None
    return signed / total
