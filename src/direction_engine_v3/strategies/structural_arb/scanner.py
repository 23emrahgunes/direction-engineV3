"""Model-free complete-set structural arbitrage scanner."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from enum import StrEnum

from direction_engine_v3.domain import Market, OrderSide, OutcomeSide
from direction_engine_v3.domain._validation import require_decimal, require_text, require_utc
from direction_engine_v3.market_data import FeeSchedule, PolymarketBook
from direction_engine_v3.pricing import (
    DepthSimulation,
    LiquidityRole,
    PricingPolicy,
    simulate_depth,
)

_ZERO = Decimal("0")
_ONE = Decimal("1")
_BPS = Decimal("10000")
_FIVE = Decimal("5")


class StructuralAction(StrEnum):
    BUY_MERGE = "BUY_MERGE"
    SPLIT_SELL = "SPLIT_SELL"


class CompleteSetStatus(StrEnum):
    CANDIDATE = "CANDIDATE"
    WATCHLIST = "WATCHLIST"
    ABSTAIN = "ABSTAIN"


class CompleteSetReason(StrEnum):
    THICK_COMPLETE_SET_EDGE = "THICK_COMPLETE_SET_EDGE"
    WATCHLIST_COMPLETE_SET_EDGE = "WATCHLIST_COMPLETE_SET_EDGE"
    NET_ECONOMICS_ABOVE_WATCHLIST = "NET_ECONOMICS_ABOVE_WATCHLIST"
    INSUFFICIENT_PAIRED_DEPTH = "INSUFFICIENT_PAIRED_DEPTH"
    ONE_LEG_RISK_TOO_HIGH = "ONE_LEG_RISK_TOO_HIGH"
    LADDER_GAP_TOO_WIDE = "LADDER_GAP_TOO_WIDE"


@dataclass(frozen=True, slots=True)
class StructuralPolicy:
    target_shares: Decimal
    minimum_net_profit: Decimal
    cycle_buffer_bps: Decimal
    max_pair_skew: timedelta
    pricing: PricingPolicy

    def __post_init__(self) -> None:
        require_decimal(
            "target_shares", self.target_shares, minimum=_ZERO, minimum_exclusive=True
        )
        require_decimal("minimum_net_profit", self.minimum_net_profit, minimum=_ZERO)
        require_decimal("cycle_buffer_bps", self.cycle_buffer_bps, minimum=_ZERO)
        if self.max_pair_skew < timedelta(0):
            raise ValueError("max_pair_skew must be non-negative")
        if not isinstance(self.pricing, PricingPolicy):
            raise TypeError("pricing must be a PricingPolicy")


@dataclass(frozen=True, slots=True)
class CompleteSetScannerPolicy:
    target_shares: Decimal = _FIVE
    candidate_cost_max: Decimal = Decimal("0.85")
    watchlist_cost_max: Decimal = Decimal("0.90")
    cycle_buffer_bps: Decimal = Decimal("10")
    max_pair_skew: timedelta = timedelta(seconds=5)
    max_ladder_gap_per_share: Decimal = Decimal("0.25")
    pricing: PricingPolicy | None = None

    def __post_init__(self) -> None:
        require_decimal(
            "target_shares", self.target_shares, minimum=_ZERO, minimum_exclusive=True
        )
        require_decimal("candidate_cost_max", self.candidate_cost_max, minimum=_ZERO)
        require_decimal("watchlist_cost_max", self.watchlist_cost_max, minimum=_ZERO)
        require_decimal("cycle_buffer_bps", self.cycle_buffer_bps, minimum=_ZERO)
        require_decimal("max_ladder_gap_per_share", self.max_ladder_gap_per_share, minimum=_ZERO)
        if self.candidate_cost_max > self.watchlist_cost_max:
            raise ValueError("candidate_cost_max cannot exceed watchlist_cost_max")
        if self.max_pair_skew < timedelta(0):
            raise ValueError("max_pair_skew must be non-negative")
        if self.pricing is not None and not isinstance(self.pricing, PricingPolicy):
            raise TypeError("pricing must be a PricingPolicy")


@dataclass(frozen=True, slots=True)
class StructuralOpportunity:
    opportunity_id: str
    action: StructuralAction
    market_id: str
    condition_id: str
    shares: Decimal
    up: DepthSimulation
    down: DepthSimulation
    combined_price_per_share: Decimal
    cycle_buffer_usdc: Decimal
    expected_net_profit: Decimal
    observed_at: datetime

    def __post_init__(self) -> None:
        require_text("opportunity_id", self.opportunity_id)
        if not isinstance(self.action, StructuralAction):
            raise TypeError("action must be a StructuralAction")
        require_text("market_id", self.market_id)
        require_text("condition_id", self.condition_id)
        require_decimal("shares", self.shares, minimum=_ZERO, minimum_exclusive=True)
        require_decimal("combined_price_per_share", self.combined_price_per_share)
        require_decimal("cycle_buffer_usdc", self.cycle_buffer_usdc, minimum=_ZERO)
        require_decimal("expected_net_profit", self.expected_net_profit)
        require_utc("observed_at", self.observed_at)


@dataclass(frozen=True, slots=True)
class StructuralScan:
    action: StructuralAction
    market_id: str
    observed_at: datetime
    reason: str
    opportunity: StructuralOpportunity | None

    def __post_init__(self) -> None:
        if not isinstance(self.action, StructuralAction):
            raise TypeError("action must be a StructuralAction")
        require_text("market_id", self.market_id)
        require_utc("observed_at", self.observed_at)
        require_text("reason", self.reason)
        if self.opportunity is not None and self.opportunity.market_id != self.market_id:
            raise ValueError("opportunity market identity mismatch")


@dataclass(frozen=True, slots=True)
class CompleteSetSideDiagnostics:
    token_id: str
    requested_quantity: Decimal
    executable_depth: Decimal
    filled_quantity: Decimal
    fill_fraction: Decimal
    level_count: int
    used_levels: int
    vwap: Decimal | None
    worst_price: Decimal | None
    all_in_cost_per_share: Decimal | None
    depth_impact_per_share: Decimal | None
    reason: str

    def as_dict(self) -> dict[str, object]:
        return {
            "token_id": self.token_id,
            "requested_quantity": str(self.requested_quantity),
            "executable_depth": str(self.executable_depth),
            "filled_quantity": str(self.filled_quantity),
            "fill_fraction": str(self.fill_fraction),
            "level_count": self.level_count,
            "used_levels": self.used_levels,
            "vwap": _decimal_or_none(self.vwap),
            "worst_price": _decimal_or_none(self.worst_price),
            "all_in_cost_per_share": _decimal_or_none(self.all_in_cost_per_share),
            "depth_impact_per_share": _decimal_or_none(self.depth_impact_per_share),
            "reason": self.reason,
        }


@dataclass(frozen=True, slots=True)
class CompleteSetScannerResult:
    market_id: str
    condition_id: str
    asset: str
    horizon: str
    observed_at: datetime
    status: CompleteSetStatus
    reason: CompleteSetReason
    target_shares: Decimal
    complete_set_cost: Decimal | None
    expected_gross_edge: Decimal | None
    cycle_buffer_usdc: Decimal | None
    expected_net_profit: Decimal | None
    thin_leg_first: str | None
    pair_skew_seconds: Decimal
    up: CompleteSetSideDiagnostics
    down: CompleteSetSideDiagnostics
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
            "complete_set_cost_5": _decimal_or_none(self.complete_set_cost),
            "expected_gross_edge": _decimal_or_none(self.expected_gross_edge),
            "cycle_buffer_usdc": _decimal_or_none(self.cycle_buffer_usdc),
            "expected_net_profit": _decimal_or_none(self.expected_net_profit),
            "thin_leg_first": self.thin_leg_first,
            "pair_skew_seconds": str(self.pair_skew_seconds),
            "up": self.up.as_dict(),
            "down": self.down.as_dict(),
            "paper_canary_enabled": self.paper_canary_enabled,
            "real_order_submission": self.real_order_submission,
        }


def scan_complete_set(
    market: Market,
    up_book: PolymarketBook,
    down_book: PolymarketBook,
    up_fee: FeeSchedule,
    down_fee: FeeSchedule,
    *,
    action: StructuralAction,
    observed_at: datetime,
    policy: StructuralPolicy,
) -> StructuralScan:
    """Evaluate parity from executable levels only; no forecasting model is consumed."""

    require_utc("observed_at", observed_at)
    if not isinstance(action, StructuralAction):
        raise TypeError("action must be a StructuralAction")
    if not isinstance(policy, StructuralPolicy):
        raise TypeError("policy must be a StructuralPolicy")
    _require_pair_identity(market, up_book, down_book)
    _require_synchronized(up_book, down_book, policy.max_pair_skew)
    side = OrderSide.BUY if action is StructuralAction.BUY_MERGE else OrderSide.SELL
    limit = _ONE if side is OrderSide.BUY else _ZERO
    up = simulate_depth(
        up_book,
        up_fee,
        side=side,
        requested_quantity=policy.target_shares,
        limit_price=limit,
        role=LiquidityRole.TAKER,
        observed_at=observed_at,
        policy=policy.pricing,
    )
    down = simulate_depth(
        down_book,
        down_fee,
        side=side,
        requested_quantity=policy.target_shares,
        limit_price=limit,
        role=LiquidityRole.TAKER,
        observed_at=observed_at,
        policy=policy.pricing,
    )
    if up.fill_fraction != _ONE or down.fill_fraction != _ONE:
        return StructuralScan(
            action, market.market_id, observed_at, "INSUFFICIENT_PAIRED_DEPTH", None
        )
    if action is StructuralAction.BUY_MERGE:
        if up.all_in_cost_per_share is None or down.all_in_cost_per_share is None:
            raise RuntimeError("BUY simulation omitted all-in cost")
        combined = up.all_in_cost_per_share + down.all_in_cost_per_share
        gross_profit = policy.target_shares * (_ONE - combined)
    else:
        if up.net_proceeds_per_share is None or down.net_proceeds_per_share is None:
            raise RuntimeError("SELL simulation omitted net proceeds")
        combined = up.net_proceeds_per_share + down.net_proceeds_per_share
        gross_profit = policy.target_shares * (combined - _ONE)
    cycle_buffer = policy.target_shares * policy.cycle_buffer_bps / _BPS
    net_profit = gross_profit - cycle_buffer
    if net_profit < policy.minimum_net_profit:
        return StructuralScan(
            action, market.market_id, observed_at, "NET_ECONOMICS_BELOW_MINIMUM", None
        )
    identity = f"{market.condition_id}:{action.value}:{int(observed_at.timestamp() * 1000)}"
    opportunity = StructuralOpportunity(
        opportunity_id=identity,
        action=action,
        market_id=market.market_id,
        condition_id=market.condition_id,
        shares=policy.target_shares,
        up=up,
        down=down,
        combined_price_per_share=combined,
        cycle_buffer_usdc=cycle_buffer,
        expected_net_profit=net_profit,
        observed_at=observed_at,
    )
    return StructuralScan(action, market.market_id, observed_at, "EXECUTABLE", opportunity)


def scan_5_share_complete_set(
    market: Market,
    up_book: PolymarketBook,
    down_book: PolymarketBook,
    up_fee: FeeSchedule,
    down_fee: FeeSchedule,
    *,
    observed_at: datetime,
    policy: CompleteSetScannerPolicy | None = None,
    paper_canary_enabled: bool = False,
) -> CompleteSetScannerResult:
    """Read-only 5-share UP+DOWN complete-set scanner.

    This scanner consumes executable ask ladders on both outcomes and returns
    diagnostics only. It never creates an execution plan or calls a gateway.
    """

    require_utc("observed_at", observed_at)
    scan_policy = policy or CompleteSetScannerPolicy(
        pricing=PricingPolicy(
            max_book_age=timedelta(seconds=30),
            max_fee_age=timedelta(seconds=30),
            slippage_buffer_bps=Decimal("10"),
            fee_buffer_bps=Decimal("500"),
        )
    )
    if scan_policy.pricing is None:
        raise ValueError("complete-set scanner pricing policy is required")
    _require_pair_identity(market, up_book, down_book)
    _require_synchronized(up_book, down_book, scan_policy.max_pair_skew)
    up = simulate_depth(
        up_book,
        up_fee,
        side=OrderSide.BUY,
        requested_quantity=scan_policy.target_shares,
        limit_price=_ONE,
        role=LiquidityRole.TAKER,
        observed_at=observed_at,
        policy=scan_policy.pricing,
    )
    down = simulate_depth(
        down_book,
        down_fee,
        side=OrderSide.BUY,
        requested_quantity=scan_policy.target_shares,
        limit_price=_ONE,
        role=LiquidityRole.TAKER,
        observed_at=observed_at,
        policy=scan_policy.pricing,
    )
    up_diag = _complete_set_side_diagnostics(up_book, up)
    down_diag = _complete_set_side_diagnostics(down_book, down)
    pair_skew = _pair_skew_seconds(up_book, down_book)
    thin_leg = _thin_leg_first(up, down)
    full_up = up.fill_fraction == _ONE
    full_down = down.fill_fraction == _ONE
    if not full_up or not full_down:
        reason = (
            CompleteSetReason.ONE_LEG_RISK_TOO_HIGH
            if full_up != full_down
            else CompleteSetReason.INSUFFICIENT_PAIRED_DEPTH
        )
        return CompleteSetScannerResult(
            market_id=market.market_id,
            condition_id=market.condition_id,
            asset=market.asset.value,
            horizon=market.horizon.value,
            observed_at=observed_at,
            status=CompleteSetStatus.ABSTAIN,
            reason=reason,
            target_shares=scan_policy.target_shares,
            complete_set_cost=None,
            expected_gross_edge=None,
            cycle_buffer_usdc=None,
            expected_net_profit=None,
            thin_leg_first=thin_leg,
            pair_skew_seconds=pair_skew,
            up=up_diag,
            down=down_diag,
            paper_canary_enabled=paper_canary_enabled,
        )
    if up.all_in_cost_per_share is None or down.all_in_cost_per_share is None:
        raise RuntimeError("complete-set BUY simulation omitted all-in cost")
    complete_set_cost = up.all_in_cost_per_share + down.all_in_cost_per_share
    cycle_buffer = scan_policy.target_shares * scan_policy.cycle_buffer_bps / _BPS
    gross_edge = scan_policy.target_shares * (_ONE - complete_set_cost)
    net_profit = gross_edge - cycle_buffer
    largest_gap = max(
        up.depth_impact_per_share or _ZERO,
        down.depth_impact_per_share or _ZERO,
    )
    if largest_gap > scan_policy.max_ladder_gap_per_share:
        status = CompleteSetStatus.ABSTAIN
        reason = CompleteSetReason.LADDER_GAP_TOO_WIDE
    elif complete_set_cost <= scan_policy.candidate_cost_max:
        status = CompleteSetStatus.CANDIDATE
        reason = CompleteSetReason.THICK_COMPLETE_SET_EDGE
    elif complete_set_cost <= scan_policy.watchlist_cost_max:
        status = CompleteSetStatus.WATCHLIST
        reason = CompleteSetReason.WATCHLIST_COMPLETE_SET_EDGE
    else:
        status = CompleteSetStatus.ABSTAIN
        reason = CompleteSetReason.NET_ECONOMICS_ABOVE_WATCHLIST
    return CompleteSetScannerResult(
        market_id=market.market_id,
        condition_id=market.condition_id,
        asset=market.asset.value,
        horizon=market.horizon.value,
        observed_at=observed_at,
        status=status,
        reason=reason,
        target_shares=scan_policy.target_shares,
        complete_set_cost=complete_set_cost,
        expected_gross_edge=gross_edge,
        cycle_buffer_usdc=cycle_buffer,
        expected_net_profit=net_profit,
        thin_leg_first=thin_leg,
        pair_skew_seconds=pair_skew,
        up=up_diag,
        down=down_diag,
        paper_canary_enabled=paper_canary_enabled,
    )


def _require_pair_identity(
    market: Market, up_book: PolymarketBook, down_book: PolymarketBook
) -> None:
    expected = {token.outcome: token.token_id for token in market.tokens}
    if up_book.condition_id != market.condition_id or down_book.condition_id != market.condition_id:
        raise ValueError("book condition identity mismatch")
    if up_book.token_id != expected[OutcomeSide.UP]:
        raise ValueError("UP book token identity mismatch")
    if down_book.token_id != expected[OutcomeSide.DOWN]:
        raise ValueError("DOWN book token identity mismatch")


def _require_synchronized(
    up_book: PolymarketBook, down_book: PolymarketBook, max_pair_skew: timedelta
) -> None:
    up_ts = up_book.lineage.source_ts
    down_ts = down_book.lineage.source_ts
    if up_ts is None or down_ts is None:
        raise ValueError("paired books require source timestamps")
    if abs(up_ts - down_ts) > max_pair_skew:
        raise ValueError("paired books exceed maximum source-time skew")
    if abs(up_book.lineage.recv_ts - down_book.lineage.recv_ts) > max_pair_skew:
        raise ValueError("paired books exceed maximum receive-time skew")


def _complete_set_side_diagnostics(
    book: PolymarketBook, simulation: DepthSimulation
) -> CompleteSetSideDiagnostics:
    reason = "READY" if simulation.fill_fraction == _ONE else "INSUFFICIENT_DEPTH"
    return CompleteSetSideDiagnostics(
        token_id=simulation.token_id,
        requested_quantity=simulation.requested_quantity,
        executable_depth=simulation.executable_depth,
        filled_quantity=simulation.filled_quantity,
        fill_fraction=simulation.fill_fraction,
        level_count=len(book.asks),
        used_levels=len(simulation.fills),
        vwap=simulation.vwap,
        worst_price=simulation.worst_price,
        all_in_cost_per_share=simulation.all_in_cost_per_share,
        depth_impact_per_share=simulation.depth_impact_per_share,
        reason=reason,
    )


def _thin_leg_first(up: DepthSimulation, down: DepthSimulation) -> str:
    if up.executable_depth < down.executable_depth:
        return "UP"
    if down.executable_depth < up.executable_depth:
        return "DOWN"
    up_levels = len(up.fills)
    down_levels = len(down.fills)
    if up_levels > down_levels:
        return "UP"
    if down_levels > up_levels:
        return "DOWN"
    return "UP"


def _pair_skew_seconds(up_book: PolymarketBook, down_book: PolymarketBook) -> Decimal:
    up_ts = up_book.lineage.source_ts
    down_ts = down_book.lineage.source_ts
    if up_ts is None or down_ts is None:
        return _ZERO
    return Decimal(str(abs((up_ts - down_ts).total_seconds())))


def _decimal_or_none(value: Decimal | None) -> str | None:
    return None if value is None else str(value)
