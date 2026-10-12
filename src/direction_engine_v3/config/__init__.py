"""Fail-safe bootstrap configuration."""

from direction_engine_v3.config.settings import (
    APP_MODE,
    LIVE_AUTO_ARM,
    LIVE_TRADING_ENABLED,
    PAPER_INITIAL_EQUITY_USDC,
    STRUCTURAL_PAPER_CANARY_ENABLED,
    SUPPORTED_ASSETS,
    SUPPORTED_HORIZONS,
    BootstrapSettings,
)

__all__ = [
    "APP_MODE",
    "LIVE_AUTO_ARM",
    "LIVE_TRADING_ENABLED",
    "PAPER_INITIAL_EQUITY_USDC",
    "STRUCTURAL_PAPER_CANARY_ENABLED",
    "SUPPORTED_ASSETS",
    "SUPPORTED_HORIZONS",
    "BootstrapSettings",
]
