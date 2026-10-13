"""Read-only maker/inventory shadow simulation for structural research."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from enum import StrEnum

from direction_engine_v3.domain import Market, OrderSide, OutcomeSide
from direction_engine_v3.domain._validation import require_decimal, require_utc
from direction_engine_v3.market_data import FeeSchedule, PolymarketBook
from direction_engine_v3.pricing import LiquidityRole, PricingPolicy, simulate_depth
from direction_engine_v3.pricing.fees import (
    PricingUnavailableError,
    quote_fee,
    require_fee_schedule,
)

_ZERO = Decimal("0")
_ONE = Decimal("1")
_FIVE = Decimal("5")


class MakerShadowStatus(StrEnum):
    MAKER_SHADOW_CANDIDATE = "MAKER_SHADOW_CANDIDATE"
    WATCHLIST = "WATCHLIST"
    ABSTAIN = "ABSTAIN"


class MakerShadowReason(StrEnum):
    MAKER_SHADOW_EDGE_READY = "MAKER_SHADOW_EDGE_READY"
    WATCHLIST_MAKER_SHADOW_EDGE = "WATCHLIST_MAKER_SHADOW_EDGE"
    EXPECTED_MAKER_EDGE_TOO_SMALL = "EXPECTED_MAKER_EDGE_TOO_SMALL"
    SPREAD_TOO_NARROW = "SPREAD_TOO_NARROW"
    BOOK_STALE = "BOOK_STALE"
    FEE_STALE = "FEE_STALE"
    TOKEN_MAPPING_INVALID = "TOKEN_MAPPING_INVALID"
    QUEUE_DEPTH_TOO_THICK = "QUEUE_DEPTH_TOO_THICK"
    ONE_LEG_RISK_TOO_HIGH = "ONE_LEG_RISK_TOO_HIGH"
    UNWIND_NOT_FEASIBLE = "UNWIND_NOT_FEASIBLE"
    INSUFFICIENT_BOOK_DEPTH = "INSUFFICIENT_BOOK_DEPTH"


class FillLikelihoodBand(StrEnum):
    HIGH = "HIGH"
    MEDIUM = "MEDIUM"
    LOW = "LOW"
    NOT_QUOTABLE = "NOT_QUOTABLE"


@dataclass(frozen=True, slots=True)
class MakerShadowPolicy:
    target_shares: Decimal = _FIVE
    candidate_edge_min: Decimal = Decimal("0.05")
    watchlist_edge_min: Decimal = Decimal("0.01")
    max_ahead_depth: Decimal = Decimal("50")
    max_one_leg_loss: Decimal = Decimal("0.25")
    unwind_horizon: timedelta = timedelta(seconds=5)
    pricing: PricingPolicy | None = None

    def __post_init__(self) -> None:
        require_decimal(
            "target_shares", self.target_shares, minimum=_ZERO, minimum_exclusive=True
        )
        require_decimal("candidate_edge_min", self.candidate_edge_min, minimum=_ZERO)
        require_decimal("watchlist_edge_min", self.watchlist_edge_min, minimum=_ZERO)
        require_decimal("max_ahead_depth", self.max_ahead_depth, minimum=_ZERO)
        require_decimal("max_one_leg_loss", self.max_one_leg_loss, minimum=_ZERO)
        if self.candidate_edge_min < self.watchlist_edge_min:
            raise ValueError("candidate_edge_min cannot be below watchlist_edge_min")
        if self.unwind_horizon <= timedelta(0):
            raise ValueError("unwind_horizon must be positive")
        if self.pricing is not None and not isinstance(self.pricing, PricingPolicy):
            raise TypeError("pricing must be a PricingPolicy")


@dataclass(frozen=True, slots=True)
class MakerQuoteDiagnostics:
    token_id: str
    side: str
    best_bid: Decimal | None
    best_ask: Decimal | None
    spread: Decimal | None
    quote_price: Decimal | None
    quote_distance_to_ask: Decimal | None
    ahead_of_quote_depth: Decimal
    executable_opposite_depth: Decimal
    book_age_seconds: Decimal | None
    fee_age_seconds: Decimal | None
    fill_likelihood: FillLikelihoodBand
    reason: str

    def as_dict(self) -> dict[str, object]:
        return {
            "token_id": self.token_id,
            "side": self.side,
            "best_bid": _decimal_or_none(self.best_bid),
            "best_ask": _decimal_or_none(self.best_ask),
            "spread": _decimal_or_none(self.spread),
            "quote_price": _decimal_or_none(self.quote_price),
            "quote_distance_to_ask": _decimal_or_none(self.quote_distance_to_ask),
            "ahead_of_quote_depth": str(self.ahead_of_quote_depth),
            "executable_opposite_depth": str(self.executable_opposite_depth),
            "book_age_seconds": _decimal_or_none(self.book_age_seconds),
            "fee_age_seconds": _decimal_or_none(self.fee_age_seconds),
            "fill_likelihood": self.fill_likelihood.value,
            "reason": self.reason,
        }


@dataclass(frozen=True, slots=True)
class OneLegRiskDiagnostics:
    filled_side: str
    hedge_feasible: bool
    unwind_feasible: bool
    estimated_hedge_cost: Decimal | None
    estimated_unwind_loss: Decimal | None
    residual_exposure: Decimal
    worst_case_loss: Decimal | None
    reason: str

    def as_dict(self) -> dict[str, object]:
        return {
            "filled_side": self.filled_side,
            "hedge_feasible": self.hedge_feasible,
            "unwind_feasible": self.unwind_feasible,
            "estimated_hedge_cost": _decimal_or_none(self.estimated_hedge_cost),
            "estimated_unwind_loss": _decimal_or_none(self.estimated_unwind_loss),
            "residual_exposure": str(self.residual_exposure),
            "worst_case_loss": _decimal_or_none(self.worst_case_loss),
            "reason": self.reason,
        }


@dataclass(frozen=True, slots=True)
class MakerShadowResult:
    market_id: str
    condition_id: str
    asset: str
    horizon: str
    observed_at: datetime
    status: MakerShadowStatus
    reason: MakerShadowReason
    target_shares: Decimal
    expected_maker_edge: Decimal | None
    complete_set_quote_cost: Decimal | None
    max_simulated_one_leg_loss: Decimal | None
    canary_eligible: bool
    up_quote: MakerQuoteDiagnostics
    down_quote: MakerQuoteDiagnostics
    up_fill_risk: OneLegRiskDiagnostics | None
    down_fill_risk: OneLegRiskDiagnostics | None
    simulated_active_market_cap: int = 1
    paper_canary_enabled: bool = False
    real_order_submission: bool = False

    def as_dict(self) -> dict[str, object]:
        return {
            "market_id": self.market_id,
            "condition_id": self.condition_id,
            "asset": self.asset,
            "horizon": self.horizon,
            "observed_at": self.observed_at.isoformat(),
            "status": self.status.value,
            "reason": self.reason.value,
            "target_shares": str(self.target_shares),
            "expected_maker_edge": _decimal_or_none(self.expected_maker_edge),
            "complete_set_quote_cost": _decimal_or_none(self.complete_set_quote_cost),
            "max_simulated_one_leg_loss": _decimal_or_none(
                self.max_simulated_one_leg_loss
            ),
            "canary_eligible": self.canary_eligible,
            "simulated_active_market_cap": self.simulated_active_market_cap,
            "up_quote": self.up_quote.as_dict(),
            "down_quote": self.down_quote.as_dict(),
            "one_leg_risk": {
                "up_fill": (
                    None if self.up_fill_risk is None else self.up_fill_risk.as_dict()
                ),
                "down_fill": (
                    None
                    if self.down_fill_risk is None
                    else self.down_fill_risk.as_dict()
                ),
            },
            "paper_canary_enabled": self.paper_canary_enabled,
            "real_order_submission": self.real_order_submission,
        }


def simulate_maker_shadow(
    market: Market,
    up_book: PolymarketBook,
    down_book: PolymarketBook,
    up_fee: FeeSchedule,
    down_fee: FeeSchedule,
    *,
    observed_at: datetime,
    policy: MakerShadowPolicy | None = None,
    paper_canary_enabled: bool = False,
) -> MakerShadowResult:
    """Return a no-order maker/inventory canary-readiness simulation."""

    require_utc("observed_at", observed_at)
    sim_policy = policy or MakerShadowPolicy(
        pricing=PricingPolicy(
            max_book_age=timedelta(seconds=30),
            max_fee_age=timedelta(seconds=30),
            slippage_buffer_bps=Decimal("10"),
            fee_buffer_bps=Decimal("500"),
        )
    )
    if sim_policy.pricing is None:
        raise ValueError("maker shadow pricing policy is required")
    expected_tokens = {token.outcome: token.token_id for token in market.tokens}
    if up_book.token_id != expected_tokens[OutcomeSide.UP]:
        return _abstain(
            market,
            up_book,
            down_book,
            up_fee,
            down_fee,
            observed_at=observed_at,
            policy=sim_policy,
            reason=MakerShadowReason.TOKEN_MAPPING_INVALID,
            paper_canary_enabled=paper_canary_enabled,
        )
    if down_book.token_id != expected_tokens[OutcomeSide.DOWN]:
        return _abstain(
            market,
            up_book,
            down_book,
            up_fee,
            down_fee,
            observed_at=observed_at,
            policy=sim_policy,
            reason=MakerShadowReason.TOKEN_MAPPING_INVALID,
            paper_canary_enabled=paper_canary_enabled,
        )
    try:
        _require_fresh(up_book, up_fee, observed_at=observed_at, policy=sim_policy.pricing)
        _require_fresh(
            down_book, down_fee, observed_at=observed_at, policy=sim_policy.pricing
        )
    except PricingUnavailableError as exc:
        reason = _freshness_reason(exc)
        return _abstain(
            market,
            up_book,
            down_book,
            up_fee,
            down_fee,
            observed_at=observed_at,
            policy=sim_policy,
            reason=reason,
            paper_canary_enabled=paper_canary_enabled,
        )

    up_quote = _quote_diagnostics(
        up_book, up_fee, observed_at=observed_at, policy=sim_policy, label="UP"
    )
    down_quote = _quote_diagnostics(
        down_book, down_fee, observed_at=observed_at, policy=sim_policy, label="DOWN"
    )
    if up_quote.quote_price is None or down_quote.quote_price is None:
        return _result(
            market,
            observed_at=observed_at,
            target_shares=sim_policy.target_shares,
            up_quote=up_quote,
            down_quote=down_quote,
            paper_canary_enabled=paper_canary_enabled,
            status=MakerShadowStatus.ABSTAIN,
            reason=_quote_failure_reason(up_quote, down_quote),
            expected_maker_edge=None,
            complete_set_quote_cost=None,
            max_simulated_one_leg_loss=None,
            canary_eligible=False,
            up_fill_risk=None,
            down_fill_risk=None,
        )
    if (
        up_quote.ahead_of_quote_depth > sim_policy.max_ahead_depth
        or down_quote.ahead_of_quote_depth > sim_policy.max_ahead_depth
    ):
        return _result(
            market,
            observed_at=observed_at,
            target_shares=sim_policy.target_shares,
            up_quote=up_quote,
            down_quote=down_quote,
            paper_canary_enabled=paper_canary_enabled,
            status=MakerShadowStatus.ABSTAIN,
            reason=MakerShadowReason.QUEUE_DEPTH_TOO_THICK,
            expected_maker_edge=None,
            complete_set_quote_cost=None,
            max_simulated_one_leg_loss=None,
            canary_eligible=False,
            up_fill_risk=None,
            down_fill_risk=None,
        )

    up_maker_fee = quote_fee(
        up_fee,
        quantity=sim_policy.target_shares,
        price=up_quote.quote_price,
        role=LiquidityRole.MAKER,
    ).fee_usdc
    down_maker_fee = quote_fee(
        down_fee,
        quantity=sim_policy.target_shares,
        price=down_quote.quote_price,
        role=LiquidityRole.MAKER,
    ).fee_usdc
    quote_cost = (
        up_quote.quote_price
        + down_quote.quote_price
        + ((up_maker_fee + down_maker_fee) / sim_policy.target_shares)
    )
    edge = _ONE - quote_cost
    up_risk = _one_leg_risk(
        filled_side=OutcomeSide.UP,
        filled_quote=up_quote.quote_price,
        filled_book=up_book,
        other_book=down_book,
        filled_fee=up_fee,
        other_fee=down_fee,
        observed_at=observed_at,
        policy=sim_policy,
    )
    down_risk = _one_leg_risk(
        filled_side=OutcomeSide.DOWN,
        filled_quote=down_quote.quote_price,
        filled_book=down_book,
        other_book=up_book,
        filled_fee=down_fee,
        other_fee=up_fee,
        observed_at=observed_at,
        policy=sim_policy,
    )
    losses = [
        risk.worst_case_loss
        for risk in (up_risk, down_risk)
        if risk.worst_case_loss is not None
    ]
    max_loss = max(losses) if losses else None
    up_unavailable = not up_risk.hedge_feasible and not up_risk.unwind_feasible
    down_unavailable = not down_risk.hedge_feasible and not down_risk.unwind_feasible
    if max_loss is None or up_unavailable or down_unavailable:
        reason = MakerShadowReason.UNWIND_NOT_FEASIBLE
        status = MakerShadowStatus.ABSTAIN
    elif max_loss > sim_policy.max_one_leg_loss:
        reason = MakerShadowReason.ONE_LEG_RISK_TOO_HIGH
        status = MakerShadowStatus.ABSTAIN
    elif edge >= sim_policy.candidate_edge_min:
        reason = MakerShadowReason.MAKER_SHADOW_EDGE_READY
        status = MakerShadowStatus.MAKER_SHADOW_CANDIDATE
    elif edge >= sim_policy.watchlist_edge_min:
        reason = MakerShadowReason.WATCHLIST_MAKER_SHADOW_EDGE
        status = MakerShadowStatus.WATCHLIST
    else:
        reason = MakerShadowReason.EXPECTED_MAKER_EDGE_TOO_SMALL
        status = MakerShadowStatus.ABSTAIN
    return _result(
        market,
        observed_at=observed_at,
        target_shares=sim_policy.target_shares,
        up_quote=up_quote,
        down_quote=down_quote,
        paper_canary_enabled=paper_canary_enabled,
        status=status,
        reason=reason,
        expected_maker_edge=edge,
        complete_set_quote_cost=quote_cost,
        max_simulated_one_leg_loss=max_loss,
        canary_eligible=status is MakerShadowStatus.MAKER_SHADOW_CANDIDATE,
        up_fill_risk=up_risk,
        down_fill_risk=down_risk,
    )


def _quote_diagnostics(
    book: PolymarketBook,
    fee: FeeSchedule,
    *,
    observed_at: datetime,
    policy: MakerShadowPolicy,
    label: str,
) -> MakerQuoteDiagnostics:
    best_bid = book.bids[0].price if book.bids else None
    best_ask = book.asks[0].price if book.asks else None
    executable_opposite_depth = sum((level.quantity for level in book.asks), _ZERO)
    if best_bid is None or best_ask is None:
        return _quote_row(
            book,
            fee,
            observed_at=observed_at,
            label=label,
            reason=MakerShadowReason.INSUFFICIENT_BOOK_DEPTH.value,
            best_bid=best_bid,
            best_ask=best_ask,
            quote_price=None,
            executable_opposite_depth=executable_opposite_depth,
        )
    spread = best_ask - best_bid
    if spread <= book.tick_size:
        return _quote_row(
            book,
            fee,
            observed_at=observed_at,
            label=label,
            reason=MakerShadowReason.SPREAD_TOO_NARROW.value,
            best_bid=best_bid,
            best_ask=best_ask,
            quote_price=None,
            executable_opposite_depth=executable_opposite_depth,
        )
    quote_price = best_bid + book.tick_size
    if quote_price >= best_ask:
        return _quote_row(
            book,
            fee,
            observed_at=observed_at,
            label=label,
            reason=MakerShadowReason.SPREAD_TOO_NARROW.value,
            best_bid=best_bid,
            best_ask=best_ask,
            quote_price=None,
            executable_opposite_depth=executable_opposite_depth,
        )
    ahead_depth = sum((level.quantity for level in book.bids if level.price >= best_bid), _ZERO)
    distance = best_ask - quote_price
    if distance <= book.tick_size * Decimal("2") and ahead_depth <= policy.target_shares:
        band = FillLikelihoodBand.HIGH
    elif distance <= book.tick_size * Decimal("5") and ahead_depth <= policy.target_shares * 5:
        band = FillLikelihoodBand.MEDIUM
    else:
        band = FillLikelihoodBand.LOW
    return _quote_row(
        book,
        fee,
        observed_at=observed_at,
        label=label,
        reason="QUOTE_READY",
        best_bid=best_bid,
        best_ask=best_ask,
        quote_price=quote_price,
        executable_opposite_depth=executable_opposite_depth,
        ahead_depth=ahead_depth,
        fill_likelihood=band,
    )


def _one_leg_risk(
    *,
    filled_side: OutcomeSide,
    filled_quote: Decimal,
    filled_book: PolymarketBook,
    other_book: PolymarketBook,
    filled_fee: FeeSchedule,
    other_fee: FeeSchedule,
    observed_at: datetime,
    policy: MakerShadowPolicy,
) -> OneLegRiskDiagnostics:
    assert policy.pricing is not None
    maker_fee = quote_fee(
        filled_fee,
        quantity=policy.target_shares,
        price=filled_quote,
        role=LiquidityRole.MAKER,
    ).fee_usdc
    maker_cost = filled_quote * policy.target_shares + maker_fee
    hedge = simulate_depth(
        other_book,
        other_fee,
        side=OrderSide.BUY,
        requested_quantity=policy.target_shares,
        limit_price=_ONE,
        role=LiquidityRole.TAKER,
        observed_at=observed_at,
        policy=policy.pricing,
    )
    unwind = simulate_depth(
        filled_book,
        filled_fee,
        side=OrderSide.SELL,
        requested_quantity=policy.target_shares,
        limit_price=_ZERO,
        role=LiquidityRole.TAKER,
        observed_at=observed_at,
        policy=policy.pricing,
    )
    hedge_feasible = hedge.filled_quantity == policy.target_shares
    unwind_feasible = unwind.filled_quantity == policy.target_shares
    hedge_cost = (
        hedge.all_in_cost_per_share * hedge.filled_quantity
        if hedge_feasible and hedge.all_in_cost_per_share is not None
        else None
    )
    hedge_loss = (
        None
        if hedge_cost is None
        else max(_ZERO, maker_cost + hedge_cost - policy.target_shares)
    )
    unwind_proceeds = (
        unwind.net_proceeds_per_share * unwind.filled_quantity
        if unwind_feasible and unwind.net_proceeds_per_share is not None
        else None
    )
    unwind_loss = (
        None if unwind_proceeds is None else max(_ZERO, maker_cost - unwind_proceeds)
    )
    possible_losses = [loss for loss in (hedge_loss, unwind_loss) if loss is not None]
    worst_case_loss = min(possible_losses) if possible_losses else None
    if worst_case_loss is None:
        reason = MakerShadowReason.UNWIND_NOT_FEASIBLE.value
    elif worst_case_loss > policy.max_one_leg_loss:
        reason = MakerShadowReason.ONE_LEG_RISK_TOO_HIGH.value
    else:
        reason = "ONE_LEG_RISK_ACCEPTABLE"
    return OneLegRiskDiagnostics(
        filled_side=filled_side.value,
        hedge_feasible=hedge_feasible,
        unwind_feasible=unwind_feasible,
        estimated_hedge_cost=hedge_cost,
        estimated_unwind_loss=unwind_loss,
        residual_exposure=_ZERO if (hedge_feasible or unwind_feasible) else policy.target_shares,
        worst_case_loss=worst_case_loss,
        reason=reason,
    )


def _result(
    market: Market,
    *,
    observed_at: datetime,
    target_shares: Decimal,
    up_quote: MakerQuoteDiagnostics,
    down_quote: MakerQuoteDiagnostics,
    paper_canary_enabled: bool,
    status: MakerShadowStatus,
    reason: MakerShadowReason,
    expected_maker_edge: Decimal | None,
    complete_set_quote_cost: Decimal | None,
    max_simulated_one_leg_loss: Decimal | None,
    canary_eligible: bool,
    up_fill_risk: OneLegRiskDiagnostics | None,
    down_fill_risk: OneLegRiskDiagnostics | None,
) -> MakerShadowResult:
    return MakerShadowResult(
        market_id=market.market_id,
        condition_id=market.condition_id,
        asset=market.asset.value,
        horizon=market.horizon.value,
        observed_at=observed_at,
        status=status,
        reason=reason,
        target_shares=target_shares,
        expected_maker_edge=expected_maker_edge,
        complete_set_quote_cost=complete_set_quote_cost,
        max_simulated_one_leg_loss=max_simulated_one_leg_loss,
        canary_eligible=canary_eligible,
        up_quote=up_quote,
        down_quote=down_quote,
        up_fill_risk=up_fill_risk,
        down_fill_risk=down_fill_risk,
        paper_canary_enabled=paper_canary_enabled,
    )


def _abstain(
    market: Market,
    up_book: PolymarketBook,
    down_book: PolymarketBook,
    up_fee: FeeSchedule,
    down_fee: FeeSchedule,
    *,
    observed_at: datetime,
    policy: MakerShadowPolicy,
    reason: MakerShadowReason,
    paper_canary_enabled: bool,
) -> MakerShadowResult:
    up_quote = _quote_row(
        up_book,
        up_fee,
        observed_at=observed_at,
        label="UP",
        reason=reason.value,
        best_bid=up_book.bids[0].price if up_book.bids else None,
        best_ask=up_book.asks[0].price if up_book.asks else None,
        quote_price=None,
        executable_opposite_depth=sum((level.quantity for level in up_book.asks), _ZERO),
    )
    down_quote = _quote_row(
        down_book,
        down_fee,
        observed_at=observed_at,
        label="DOWN",
        reason=reason.value,
        best_bid=down_book.bids[0].price if down_book.bids else None,
        best_ask=down_book.asks[0].price if down_book.asks else None,
        quote_price=None,
        executable_opposite_depth=sum((level.quantity for level in down_book.asks), _ZERO),
    )
    return MakerShadowResult(
        market_id=market.market_id,
        condition_id=market.condition_id,
        asset=market.asset.value,
        horizon=market.horizon.value,
        observed_at=observed_at,
        status=MakerShadowStatus.ABSTAIN,
        reason=reason,
        target_shares=policy.target_shares,
        expected_maker_edge=None,
        complete_set_quote_cost=None,
        max_simulated_one_leg_loss=None,
        canary_eligible=False,
        up_quote=up_quote,
        down_quote=down_quote,
        up_fill_risk=None,
        down_fill_risk=None,
        paper_canary_enabled=paper_canary_enabled,
    )


def _quote_row(
    book: PolymarketBook,
    fee: FeeSchedule,
    *,
    observed_at: datetime,
    label: str,
    reason: str,
    best_bid: Decimal | None,
    best_ask: Decimal | None,
    quote_price: Decimal | None,
    executable_opposite_depth: Decimal,
    ahead_depth: Decimal = _ZERO,
    fill_likelihood: FillLikelihoodBand = FillLikelihoodBand.NOT_QUOTABLE,
) -> MakerQuoteDiagnostics:
    spread = best_ask - best_bid if best_bid is not None and best_ask is not None else None
    return MakerQuoteDiagnostics(
        token_id=book.token_id,
        side=label,
        best_bid=best_bid,
        best_ask=best_ask,
        spread=spread,
        quote_price=quote_price,
        quote_distance_to_ask=(
            None if quote_price is None or best_ask is None else best_ask - quote_price
        ),
        ahead_of_quote_depth=ahead_depth,
        executable_opposite_depth=executable_opposite_depth,
        book_age_seconds=_age_seconds(observed_at, book.lineage.recv_ts),
        fee_age_seconds=_age_seconds(observed_at, fee.lineage.recv_ts),
        fill_likelihood=fill_likelihood,
        reason=reason,
    )


def _require_fresh(
    book: PolymarketBook,
    fee: FeeSchedule,
    *,
    observed_at: datetime,
    policy: PricingPolicy,
) -> None:
    simulate_depth(
        book,
        fee,
        side=OrderSide.BUY,
        requested_quantity=Decimal("0.00001"),
        limit_price=_ZERO,
        role=LiquidityRole.TAKER,
        observed_at=observed_at,
        policy=policy,
    )
    require_fee_schedule(
        fee,
        condition_id=book.condition_id,
        observed_at=observed_at,
        max_age=policy.max_fee_age,
    )


def _freshness_reason(exc: PricingUnavailableError) -> MakerShadowReason:
    text = str(exc).lower()
    if "fee" in text:
        return MakerShadowReason.FEE_STALE
    if "book" in text or "timestamp" in text:
        return MakerShadowReason.BOOK_STALE
    return MakerShadowReason.INSUFFICIENT_BOOK_DEPTH


def _quote_failure_reason(
    up: MakerQuoteDiagnostics, down: MakerQuoteDiagnostics
) -> MakerShadowReason:
    reasons = {up.reason, down.reason}
    if MakerShadowReason.SPREAD_TOO_NARROW.value in reasons:
        return MakerShadowReason.SPREAD_TOO_NARROW
    if MakerShadowReason.INSUFFICIENT_BOOK_DEPTH.value in reasons:
        return MakerShadowReason.INSUFFICIENT_BOOK_DEPTH
    return MakerShadowReason.EXPECTED_MAKER_EDGE_TOO_SMALL


def _age_seconds(observed_at: datetime, timestamp: datetime) -> Decimal:
    return Decimal(str(round((observed_at - timestamp).total_seconds(), 6)))


def _decimal_or_none(value: Decimal | None) -> str | None:
    return None if value is None else str(value)
