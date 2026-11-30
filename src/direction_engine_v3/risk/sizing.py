"""Pure Decimal Fractional Kelly sizing for binary prediction-market contracts.

Computes conservative quarter-Kelly stakes strictly capped by per-trade equity
fraction and hard USDC bounds. Never applies martingale or loss-recovery sizing.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_DOWN, Decimal

from direction_engine_v3.domain._validation import require_decimal

_ZERO = Decimal("0")
_ONE = Decimal("1")


@dataclass(frozen=True, slots=True)
class KellySizingPolicy:
    kelly_fraction: Decimal = Decimal("0.25")
    max_equity_fraction_per_trade: Decimal = Decimal("0.05")
    max_stake_usdc: Decimal = Decimal("5.00")
    min_stake_usdc: Decimal = Decimal("0.25")

    def __post_init__(self) -> None:
        require_decimal(
            "kelly_fraction",
            self.kelly_fraction,
            minimum=_ZERO,
            minimum_exclusive=True,
            maximum=_ONE,
        )
        require_decimal(
            "max_equity_fraction_per_trade",
            self.max_equity_fraction_per_trade,
            minimum=_ZERO,
            minimum_exclusive=True,
            maximum=_ONE,
        )
        require_decimal(
            "max_stake_usdc",
            self.max_stake_usdc,
            minimum=_ZERO,
            minimum_exclusive=True,
        )
        require_decimal(
            "min_stake_usdc",
            self.min_stake_usdc,
            minimum=_ZERO,
        )
        if self.min_stake_usdc > self.max_stake_usdc:
            raise ValueError("min_stake_usdc cannot exceed max_stake_usdc")


@dataclass(frozen=True, slots=True)
class KellySizingDecision:
    approved: bool
    reason: str
    full_kelly_fraction: Decimal
    applied_kelly_fraction: Decimal
    target_stake_usdc: Decimal
    target_shares: Decimal

    def as_dict(self) -> dict[str, object]:
        return {
            "kelly_approved": self.approved,
            "kelly_reason": self.reason,
            "kelly_full_fraction": str(self.full_kelly_fraction),
            "kelly_applied_fraction": str(self.applied_kelly_fraction),
            "kelly_target_stake_usdc": str(self.target_stake_usdc),
            "kelly_target_shares": str(self.target_shares),
        }


def size_binary_fractional_kelly(
    *,
    selected_probability: Decimal,
    uncertainty_buffer: Decimal,
    all_in_cost_per_share: Decimal,
    current_equity_usdc: Decimal,
    max_affordable_capital: Decimal,
    policy: KellySizingPolicy | None = None,
    minimum_order_shares: Decimal | None = None,
    size_step: Decimal | None = None,
) -> KellySizingDecision:
    """Compute conservative Fractional Kelly stake for a binary contract paying 1.0 on win.

    Exact binary Kelly fraction for conservative probability p_eff = p - u at all-in
    executable cost c in (0, 1):
        f* = (p_eff - c) / (1 - c)
    Applied fraction is min(kelly_fraction * f*, max_equity_fraction_per_trade).
    Final share quantity is quantized down to ``size_step`` (when provided) so the
    resulting order never exceeds the risk budget, and fails closed if below
    ``minimum_order_shares`` or ``min_stake_usdc``.
    """

    active_policy = policy or KellySizingPolicy()
    require_decimal("selected_probability", selected_probability, minimum=_ZERO, maximum=_ONE)
    require_decimal("uncertainty_buffer", uncertainty_buffer, minimum=_ZERO, maximum=_ONE)
    require_decimal("all_in_cost_per_share", all_in_cost_per_share, minimum=_ZERO, maximum=_ONE)
    require_decimal("current_equity_usdc", current_equity_usdc)
    require_decimal("max_affordable_capital", max_affordable_capital)
    if minimum_order_shares is not None:
        require_decimal(
            "minimum_order_shares",
            minimum_order_shares,
            minimum=_ZERO,
            minimum_exclusive=True,
        )
    if size_step is not None:
        require_decimal(
            "size_step",
            size_step,
            minimum=_ZERO,
            minimum_exclusive=True,
        )

    if (
        all_in_cost_per_share <= _ZERO
        or all_in_cost_per_share >= _ONE
        or current_equity_usdc <= _ZERO
        or max_affordable_capital <= _ZERO
    ):
        return KellySizingDecision(
            False, "KELLY_INVALID_INPUTS", _ZERO, _ZERO, _ZERO, _ZERO
        )

    effective_prob = max(_ZERO, selected_probability - uncertainty_buffer)
    net_edge = effective_prob - all_in_cost_per_share
    if net_edge <= _ZERO:
        return KellySizingDecision(
            False, "NON_POSITIVE_KELLY_EDGE", _ZERO, _ZERO, _ZERO, _ZERO
        )

    full_kelly = net_edge / (_ONE - all_in_cost_per_share)
    applied_fraction = min(
        full_kelly * active_policy.kelly_fraction,
        active_policy.max_equity_fraction_per_trade,
    )
    uncapped_stake = current_equity_usdc * applied_fraction
    target_stake = min(uncapped_stake, active_policy.max_stake_usdc, max_affordable_capital)
    if size_step is not None:
        target_stake = target_stake.quantize(Decimal("0.0001"), rounding=ROUND_DOWN)
    else:
        target_stake = target_stake.quantize(Decimal("0.0001"))

    if target_stake < active_policy.min_stake_usdc:
        return KellySizingDecision(
            False,
            "KELLY_STAKE_BELOW_MINIMUM",
            full_kelly.quantize(Decimal("0.000001")),
            applied_fraction.quantize(Decimal("0.000001")),
            _ZERO,
            _ZERO,
        )

    raw_shares = target_stake / all_in_cost_per_share
    if size_step is not None:
        steps = (raw_shares / size_step).to_integral_value(rounding=ROUND_DOWN)
        target_shares = steps * size_step
        target_stake = (target_shares * all_in_cost_per_share).quantize(
            Decimal("0.0001"), rounding=ROUND_DOWN
        )
    else:
        target_shares = raw_shares.quantize(Decimal("0.000001"))

    if target_shares <= _ZERO or (
        minimum_order_shares is not None and target_shares < minimum_order_shares
    ):
        return KellySizingDecision(
            False,
            "KELLY_STAKE_BELOW_MIN_ORDER_SIZE",
            full_kelly.quantize(Decimal("0.000001")),
            applied_fraction.quantize(Decimal("0.000001")),
            _ZERO,
            _ZERO,
        )
    if target_stake < active_policy.min_stake_usdc:
        return KellySizingDecision(
            False,
            "KELLY_STAKE_BELOW_MINIMUM",
            full_kelly.quantize(Decimal("0.000001")),
            applied_fraction.quantize(Decimal("0.000001")),
            _ZERO,
            _ZERO,
        )

    return KellySizingDecision(
        True,
        "KELLY_SIZED",
        full_kelly.quantize(Decimal("0.000001")),
        applied_fraction.quantize(Decimal("0.000001")),
        target_stake,
        target_shares,
    )
