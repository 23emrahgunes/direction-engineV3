"""Persistent SHADOW/PAPER runtime orchestration over existing V3 owners."""

import argparse
import asyncio
import json
import math
import os
import signal
import subprocess
import sys
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta, timezone
from decimal import ROUND_DOWN, Decimal
from pathlib import Path
from typing import Any, Protocol
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import aiohttp

from direction_engine_v3.adapters.binance import parse_depth_top, parse_rest_aggregate_trade
from direction_engine_v3.adapters.chainlink import PolyBoltCredentials
from direction_engine_v3.adapters.polymarket import (
    CLOB_BOOK_URL,
    CLOB_FEE_RATE_URL,
    parse_clob_book,
    parse_fee_rate,
    parse_gamma_market_discovery,
)
from direction_engine_v3.adapters.public_transport import PublicTransport
from direction_engine_v3.config import (
    APP_MODE,
    LIVE_AUTO_ARM,
    LIVE_TRADING_ENABLED,
    PAPER_INITIAL_EQUITY_USDC,
    STRUCTURAL_MAKER_PAPER_CANARY_ENABLED,
    STRUCTURAL_PAPER_CANARY_ENABLED,
)
from direction_engine_v3.domain import (
    Asset,
    DecisionAction,
    FeatureVector,
    Horizon,
    Market,
    OfficialReference,
    OrderSide,
    OutcomeSide,
    ProbabilityForecast,
    ProxyReference,
    RiskDecision,
    StrategyCandidate,
    StrategyKind,
    TradingMode,
)
from direction_engine_v3.domain._validation import require_utc
from direction_engine_v3.evaluation.sol5m_go_no_go import (
    FEATURE_NAMES as P2_3_SOL5M_FEATURE_NAMES,
)
from direction_engine_v3.evaluation.sol5m_go_no_go import (
    P2_3_SOL5M_PROSPECTIVE_CUTOFF,
    P2_3_SOL5M_PROSPECTIVE_TARGET_CHECKPOINT,
    P2_3_SOL5M_RESEARCH_NOTIONAL_USDC,
    P2_3R_SOL5M_DEFAULT_ARTIFACT_PATH,
    P23FrozenChallenger,
    load_sol5m_research_artifact,
)
from direction_engine_v3.execution import (
    PaperFillEvidence,
    PaperGateway,
    build_directional_paper_plan,
    build_structural_buy_merge_paper_plan,
)
from direction_engine_v3.features import (
    DIRECTIONAL_FEATURE_SCHEMA_V2,
    ExternalTemporalState,
    build_directional_features,
)
from direction_engine_v3.market_data import (
    SUPPORTED_MARKET_BUCKETS,
    CryptoTopOfBook,
    CryptoTrade,
    FeeSchedule,
    MarketBucket,
    MarketDataError,
    MarketDataSchemaError,
    MarketDiscovery,
    PolymarketBook,
    PriceToBeatRecord,
    ReferenceFreshnessPolicy,
    SQLitePriceToBeatRepository,
    SystemClock,
    epoch_slug,
    window_containing,
)
from direction_engine_v3.market_data.binance_runtime import (
    BinanceAssetSnapshot,
    BinanceExternalCollector,
)
from direction_engine_v3.market_data.official_runtime import (
    BinanceHourlyOfficialCollector,
    ChainlinkTwapCollector,
    OfficialPriceToBeatService,
    PriceToBeatResolution,
)
from direction_engine_v3.models import (
    PAPER_RESEARCH_BASELINE_MODEL_VERSION,
    CalibrationReadiness,
    FiveMinRuntimeArtifact,
    ModelGovernanceDecision,
    ShadowBucketModelStatus,
    ShadowModelState,
    directional_paper_governance_decision,
    load_paper_registry_from_corpus,
    load_promoted_models,
    paper_research_baseline_forecast,
)
from direction_engine_v3.pricing import (
    DepthSimulation,
    LiquidityRole,
    PricingPolicy,
    PricingUnavailableError,
    simulate_depth,
)
from direction_engine_v3.risk import (
    KellySizingPolicy,
    LiquidityEvidence,
    OpenExposure,
    PortfolioState,
    RiskPolicy,
    assess_candidate,
    size_binary_fractional_kelly,
)
from direction_engine_v3.router import (
    ClaimStatus,
    RouterClaim,
    RouterPolicy,
    RouterSnapshot,
    RoutingOpportunity,
    route_opportunities,
)
from direction_engine_v3.settlement import GammaOfficialSettlementResolver, PaperSettlementService
from direction_engine_v3.shadow.evidence import (
    AWSIdentityEvidence,
    EvidenceFingerprint,
    EvidenceWindow,
)
from direction_engine_v3.shadow.ptb_scheduler import PTBBoundaryScheduler
from direction_engine_v3.shadow.reporting import build_shadow_summary, write_reports
from direction_engine_v3.shadow.storage import (
    ShadowStartupStorageDiagnostic,
    ShadowStorageBusy,
    SQLiteShadowRepository,
)
from direction_engine_v3.storage import SQLiteDirectionalCorpusRepository, SQLitePaperRepository
from direction_engine_v3.storage.directional_corpus import (
    SOL5M_PROSPECTIVE_EVIDENCE_SCHEMA_VERSION,
)
from direction_engine_v3.strategies.directional import (
    DirectionalAssessment,
    DirectionalPolicy,
    assess_directional_edge,
    build_directional_decision_audit,
)
from direction_engine_v3.strategies.structural_arb import (
    CompleteSetScannerPolicy,
    MakerShadowPolicy,
    StructuralAction,
    StructuralOpportunity,
    StructuralPolicy,
    scan_5_share_complete_set,
    scan_complete_set,
    simulate_maker_shadow,
)

_EVENT_URL = "https://gamma-api.polymarket.com/events/slug/{slug}"
_BINANCE_DEPTH_URL = "https://api.binance.com/api/v3/depth"
_BINANCE_TRADES_URL = "https://api.binance.com/api/v3/aggTrades"
_PAPER_LABEL = "PAPER / SHADOW — NO REAL ORDER"
_DIRECTIONAL_CONSECUTIVE_LOSS_LIMIT = 10
_PAPER_CONSECUTIVE_LOSS_COOLDOWN = timedelta(hours=1)
_PAPER_DRAWDOWN_BRAKE_RATIO = Decimal("0.15")
_PAPER_MAX_OPEN_EXPOSURE_RATIO = Decimal("0.30")
_PAPER_MAX_OPEN_DIRECTIONAL_POSITIONS = 4
_PAPER_MAX_OPEN_DIRECTIONAL_POSITIONS_PER_ASSET = 1
_PAPER_BASELINE_MAX_STAKE_USDC = Decimal("1.50")
_PAPER_RECENT_PERFORMANCE_SAMPLE = 10
_PAPER_RECENT_PERFORMANCE_LIMIT = 20
_PAPER_RECENT_MIN_WIN_RATE = Decimal("0.35")
_PAPER_RECENT_MAX_LOSS_USDC = Decimal("-5.00")
_PAPER_POOR_PERFORMANCE_REDUCED_STAKE_USDC = Decimal("0.75")
_RISK_MAX_PER_ASSET_EXPOSURE_RATIO = Decimal("0.15")
_RISK_MAX_PER_HORIZON_EXPOSURE_RATIO = Decimal("0.25")
_RISK_MAX_DAILY_LOSS_RATIO = Decimal("0.10")
_RISK_MAX_DIRECTIONAL_STAKE_EQUITY_RATIO = Decimal("0.05")
_RISK_MAX_DIRECTIONAL_STAKE_CAP_USDC = Decimal("5.00")
_RISK_MAX_BOOK_AGE = timedelta(seconds=15)
_RISK_MAX_STATE_AGE = timedelta(seconds=30)
_RISK_MAX_SPREAD = Decimal("0.08")
_RISK_MAX_PRICE_IMPACT = Decimal("0.04")
_KELLY_SIZING_POLICY = KellySizingPolicy(
    kelly_fraction=Decimal("0.25"),
    max_equity_fraction_per_trade=_RISK_MAX_DIRECTIONAL_STAKE_EQUITY_RATIO,
    max_stake_usdc=_RISK_MAX_DIRECTIONAL_STAKE_CAP_USDC,
    min_stake_usdc=Decimal("0.25"),
)
_PAPER_SETTLEMENT_SCAN_TIMEOUT_SECONDS = 20.0
_SETTLEMENT_AND_REPORT_INTERVAL_SECONDS = 30.0
DEFAULT_SHADOW_EVIDENCE_RETENTION_HOURS = 24.0
_SHADOW_EVIDENCE_PRUNE_INTERVAL_SECONDS = 1800.0
_BUCKET_COLLECTION_TIMEOUT_SECONDS = 75.0


def _resolve_shadow_retention_hours(
    env: Mapping[str, str] | None = None,
) -> float | None:
    source = os.environ if env is None else env
    raw = source.get("SHADOW_EVIDENCE_RETENTION_HOURS")
    if raw is None or not raw.strip():
        return DEFAULT_SHADOW_EVIDENCE_RETENTION_HOURS
    try:
        hours = float(raw.strip())
    except ValueError as exc:
        raise ValueError(
            f"SHADOW_EVIDENCE_RETENTION_HOURS must be a non-negative number, got {raw!r}"
        ) from exc
    if not math.isfinite(hours) or hours < 0.0:
        raise ValueError(
            f"SHADOW_EVIDENCE_RETENTION_HOURS must be finite and >= 0, got {raw!r}"
        )
    if hours == 0.0:
        return None
    return hours
_PAPER_MODEL_MAX_TRAINING_RECORDS_PER_BUCKET = 2_000
_DIRECTIONAL_CHECKPOINT_TARGETS_SECONDS = (120, 90, 60, 45, 30)
_DIRECTIONAL_CHECKPOINT_TOLERANCE_SECONDS = 10
_DIRECTIONAL_FEATURE_SCHEMA_VERSION = DIRECTIONAL_FEATURE_SCHEMA_V2
_DIRECTIONAL_TEMPORAL_COMPARATOR_VERSION = "P2.1_TEMPORAL_COMPARATOR_V1"
_ASSET_NAME = {
    Asset.BTC: "bitcoin",
    Asset.ETH: "ethereum",
    Asset.SOL: "solana",
    Asset.XRP: "xrp",
}
_MONTH_NAME = (
    "",
    "january",
    "february",
    "march",
    "april",
    "may",
    "june",
    "july",
    "august",
    "september",
    "october",
    "november",
    "december",
)


class ShadowDataClient(Protocol):
    async def collect_bucket(self, bucket: MarketBucket, *, now: datetime) -> "ShadowMarketState":
        """Return one current, real-data market state for a supported bucket."""


@dataclass(frozen=True, slots=True)
class BucketPipelineStage:
    stage: str
    status: str
    observed_at: datetime
    error_type: str | None = None
    reason: str | None = None

    def as_dict(self) -> dict[str, object]:
        return {
            "stage": self.stage,
            "status": self.status,
            "observed_at": self.observed_at.isoformat(),
            "error_type": self.error_type,
            "reason": self.reason,
        }


@dataclass(frozen=True, slots=True)
class ShadowMarketState:
    bucket: MarketBucket
    discovery: MarketDiscovery | None
    up_book: PolymarketBook | None
    down_book: PolymarketBook | None
    fee_schedule: FeeSchedule | None
    proxy_reference: ProxyReference | None
    official_reference: OfficialReference | None
    observed_at: datetime
    unavailable_reason: str | None = None
    price_to_beat: PriceToBeatRecord | None = None
    directional_features: FeatureVector | None = None
    ptb_status: str = "PTB_UNAVAILABLE"
    ptb_reason: str = "OFFICIAL_PTB_UNAVAILABLE"
    feature_status: str = "FEATURES_UNAVAILABLE"
    feature_diagnostics: Mapping[str, object] | None = None
    chainlink_status: Mapping[str, object] | None = None
    binance_hourly_status: Mapping[str, object] | None = None
    pipeline_stages: tuple[BucketPipelineStage, ...] = ()
    up_fee_schedule: FeeSchedule | None = None
    down_fee_schedule: FeeSchedule | None = None
    diagnostic_directional_features: FeatureVector | None = None
    feature_integrity_comparison: Mapping[str, object] | None = None
    live_official_stream_ready: bool | None = None


@dataclass(frozen=True, slots=True)
class ShadowCycleResult:
    cycle_id: str
    started_at: datetime
    markets_discovered: int
    proxy_observations: int
    official_observations: int
    book_observations: int
    strategy_evaluations: int
    abstain_records: int
    paper_trades: int

    def as_dict(self) -> dict[str, object]:
        return {
            "cycle_id": self.cycle_id,
            "started_at": self.started_at.isoformat(),
            "markets_discovered": self.markets_discovered,
            "proxy_observations": self.proxy_observations,
            "official_observations": self.official_observations,
            "book_observations": self.book_observations,
            "strategy_evaluations": self.strategy_evaluations,
            "abstain_records": self.abstain_records,
            "paper_trades": self.paper_trades,
            "label": _PAPER_LABEL,
        }


class PublicShadowDataClient:
    """Credential-free public polling client used by the persistent VPS daemon."""

    def __init__(
        self,
        transport: PublicTransport,
        clock: SystemClock,
        *,
        official_ptb: OfficialPriceToBeatService | None = None,
        feature_state: ExternalTemporalState | None = None,
        diagnostic_feature_state: ExternalTemporalState | None = None,
        binance_collector: BinanceExternalCollector | None = None,
    ) -> None:
        self._transport = transport
        self._clock = clock
        self._official_ptb = official_ptb
        self._feature_state = feature_state
        self._diagnostic_feature_state = diagnostic_feature_state
        self._binance_collector = binance_collector
        self._cycle_binance_snapshots: dict[Asset, BinanceAssetSnapshot] = {}

    async def prepare_cycle(self, *, now: datetime) -> None:
        """Collect Binance Spot/Perp snapshots once per asset (shared across 5m/15m/1h)."""

        if self._binance_collector is None:
            self._cycle_binance_snapshots = {}
            return
        self._cycle_binance_snapshots = await self._binance_collector.collect_all_assets(now=now)

    async def collect_bucket(self, bucket: MarketBucket, *, now: datetime) -> ShadowMarketState:
        window = window_containing(bucket, now)
        slug = _slug(bucket, window.start)
        stages: list[BucketPipelineStage] = []
        discovery = await self._discover_market_with_stages(
            bucket, window_start=window.start, stages=stages
        )
        if discovery is None:
            return self._unavailable_state(bucket, stages, "MARKET_NOT_AVAILABLE")

        token_ids = {token.outcome: token.token_id for token in discovery.market.tokens}
        ptb_observed_at = self._clock.utc_now()
        ptb_resolution = await self._stage(
            stages,
            "OFFICIAL_PTB_RESOLVE",
            bucket,
            slug=slug,
            discovery=discovery,
            operation=lambda: self._resolve_ptb(
                discovery, observed_at=ptb_observed_at
            ),
        )
        if ptb_resolution is None:
            ptb_resolution = PriceToBeatResolution(
                None,
                None,
                "PTB_UNAVAILABLE",
                _latest_stage_reason(stages, "OFFICIAL_PTB_RESOLVE") or "OFFICIAL_PTB_UNAVAILABLE",
            )
        chainlink_status = None
        binance_hourly_status = None
        if self._official_ptb is not None:
            chainlink_status = self._official_ptb.chainlink_status().as_dict()
            binance_hourly_status = self._official_ptb.binance_hourly_status().as_dict()

        raw_up_book = await self._stage(
            stages,
            "CLOB_UP_BOOK_FETCH",
            bucket,
            slug=slug,
            discovery=discovery,
            operation=lambda: self._transport.get_json(
                CLOB_BOOK_URL, params={"token_id": token_ids[OutcomeSide.UP]}
            ),
        )
        up_book = None
        if raw_up_book is not None:
            up_book = self._stage_sync(
                stages,
                "CLOB_UP_BOOK_PARSE",
                bucket,
                slug=slug,
                discovery=discovery,
                operation=lambda: self._parse_book(raw_up_book),
            )
        raw_down_book = await self._stage(
            stages,
            "CLOB_DOWN_BOOK_FETCH",
            bucket,
            slug=slug,
            discovery=discovery,
            operation=lambda: self._transport.get_json(
                CLOB_BOOK_URL, params={"token_id": token_ids[OutcomeSide.DOWN]}
            ),
        )
        down_book = None
        if raw_down_book is not None:
            down_book = self._stage_sync(
                stages,
                "CLOB_DOWN_BOOK_PARSE",
                bucket,
                slug=slug,
                discovery=discovery,
                operation=lambda: self._parse_book(raw_down_book),
            )
        raw_up_fee = await self._stage(
            stages,
            "FEE_UP_FETCH",
            bucket,
            slug=slug,
            discovery=discovery,
            operation=lambda: self._transport.get_json(
                CLOB_FEE_RATE_URL, params={"token_id": token_ids[OutcomeSide.UP]}
            ),
        )
        up_fee = None
        if raw_up_fee is not None:
            up_fee = self._stage_sync(
                stages,
                "FEE_UP_PARSE",
                bucket,
                slug=slug,
                discovery=discovery,
                operation=lambda: self._parse_fee_rate(
                    raw_up_fee, discovery, OutcomeSide.UP
                ),
            )
        raw_down_fee = await self._stage(
            stages,
            "FEE_DOWN_FETCH",
            bucket,
            slug=slug,
            discovery=discovery,
            operation=lambda: self._transport.get_json(
                CLOB_FEE_RATE_URL, params={"token_id": token_ids[OutcomeSide.DOWN]}
            ),
        )
        down_fee = None
        if raw_down_fee is not None:
            down_fee = self._stage_sync(
                stages,
                "FEE_DOWN_PARSE",
                bucket,
                slug=slug,
                discovery=discovery,
                operation=lambda: self._parse_fee_rate(
                    raw_down_fee, discovery, OutcomeSide.DOWN
                ),
            )
        external_book = None
        proxy = None
        shared_binance = self._cycle_binance_snapshots.get(bucket.asset)
        if shared_binance is not None:
            external_book = shared_binance.top_of_book
            proxy = shared_binance.proxy_reference_for_market(discovery.market.market_id)
            stage_status = "PASS" if proxy is not None else "FAIL"
            stages.append(
                _stage_record(
                    "BINANCE_ASSET_SHARED",
                    stage_status,
                    shared_binance.observed_at,
                    reason=(
                        f"BINANCE_SHARED_{shared_binance.source_mode}"
                        if proxy is not None
                        else f"BINANCE_SHARED_UNAVAILABLE:{shared_binance.error or 'NO_BOOK'}"
                    ),
                )
            )
        else:
            raw_depth = await self._stage(
                stages,
                "BINANCE_DEPTH_FETCH",
                bucket,
                slug=slug,
                discovery=discovery,
                operation=lambda: self._transport.get_json(
                    _BINANCE_DEPTH_URL,
                    params={"symbol": f"{discovery.market.asset.value}USDT", "limit": "5"},
                ),
            )
            if raw_depth is not None:
                depth_observation = self._stage_sync(
                    stages,
                    "BINANCE_DEPTH_PARSE",
                    bucket,
                    slug=slug,
                    discovery=discovery,
                    operation=lambda: self._parse_proxy_depth(discovery.market, raw_depth),
                )
                if depth_observation is not None:
                    proxy, external_book = depth_observation
            raw_trade = await self._stage(
                stages,
                "BINANCE_TRADE_FETCH",
                bucket,
                slug=slug,
                discovery=discovery,
                operation=lambda: self._transport.get_json(
                    _BINANCE_TRADES_URL,
                    params={"symbol": f"{discovery.market.asset.value}USDT", "limit": "100"},
                ),
            )
            external_trades: tuple[CryptoTrade, ...] = ()
            if raw_trade is not None:
                parsed_trades = self._stage_sync(
                    stages,
                    "BINANCE_TRADE_PARSE",
                    bucket,
                    slug=slug,
                    discovery=discovery,
                    operation=lambda: self._parse_rest_trades(discovery.market, raw_trade),
                )
                if parsed_trades is not None:
                    external_trades = parsed_trades
            if proxy is not None and external_book is not None and self._feature_state is not None:
                self._feature_state.add_reference(proxy)
                self._feature_state.add_book(external_book)
                for trade_item in external_trades:
                    self._feature_state.add_trade(trade_item)
            if (
                proxy is not None
                and external_book is not None
                and self._diagnostic_feature_state is not None
            ):
                self._diagnostic_feature_state.add_reference(proxy)
                self._diagnostic_feature_state.add_book(external_book)
                for trade_item in external_trades:
                    self._diagnostic_feature_state.add_trade(trade_item)
        evaluation_at = self._clock.utc_now()
        market_lifecycle_reason = _market_lifecycle_reason(discovery.market, evaluation_at)
        if market_lifecycle_reason is not None:
            stages.append(
                _stage_record(
                    "FEATURE_BUILD",
                    "SKIPPED",
                    evaluation_at,
                    reason=market_lifecycle_reason,
                )
            )
            fee = _shared_fee_schedule(up_fee, down_fee)
            return ShadowMarketState(
                bucket=bucket,
                discovery=discovery,
                up_book=up_book,
                down_book=down_book,
                fee_schedule=fee,
                proxy_reference=proxy,
                official_reference=ptb_resolution.official_reference,
                observed_at=evaluation_at,
                unavailable_reason=market_lifecycle_reason,
                price_to_beat=ptb_resolution.price_to_beat,
                directional_features=None,
                ptb_status=ptb_resolution.ptb_status,
                ptb_reason=ptb_resolution.reason,
                feature_status=market_lifecycle_reason,
                chainlink_status=chainlink_status,
                binance_hourly_status=binance_hourly_status,
                pipeline_stages=tuple(stages),
                up_fee_schedule=up_fee,
                down_fee_schedule=down_fee,
            )
        features = None
        feature_status = "FEATURES_UNAVAILABLE"
        feature_diagnostics = None
        diagnostic_features = None
        feature_integrity_comparison = None
        if proxy is not None:
            feature_result = self._stage_sync(
                stages,
                "FEATURE_BUILD",
                bucket,
                slug=slug,
                discovery=discovery,
                operation=lambda: self._build_directional_features(
                    discovery,
                    proxy,
                    ptb_resolution.price_to_beat,
                    observed_at=evaluation_at,
                    official_reference=ptb_resolution.official_reference,
                ),
            )
            if feature_result is not None:
                features, feature_status, feature_diagnostics = feature_result
            diagnostic_features, feature_integrity_comparison = (
                self._build_feature_integrity_comparison(
                    discovery,
                    proxy,
                    ptb_resolution.price_to_beat,
                    observed_at=evaluation_at,
                    legacy_features=features,
                    legacy_status=feature_status,
                    legacy_diagnostics=feature_diagnostics,
                    official_reference=ptb_resolution.official_reference,
                )
            )
        else:
            stages.append(
                _stage_record(
                    "FEATURE_BUILD",
                    "SKIPPED",
                    self._clock.utc_now(),
                    reason="PROXY_UNAVAILABLE",
                )
            )
        fee = _shared_fee_schedule(up_fee, down_fee)
        live_official_ready: bool | None = None
        if self._official_ptb is not None and bucket.horizon is not Horizon.ONE_HOUR:
            live_stream_ready_fn = getattr(self._official_ptb, "live_stream_ready", None)
            if callable(live_stream_ready_fn):
                live_official_ready = bool(
                    live_stream_ready_fn(bucket.asset, observed_at=evaluation_at)
                )
        return ShadowMarketState(
            bucket=bucket,
            discovery=discovery,
            up_book=up_book,
            down_book=down_book,
            fee_schedule=fee,
            proxy_reference=proxy,
            official_reference=ptb_resolution.official_reference,
            observed_at=evaluation_at,
            unavailable_reason=_first_failure_reason(stages),
            price_to_beat=ptb_resolution.price_to_beat,
            directional_features=features,
            feature_diagnostics=feature_diagnostics,
            ptb_status=ptb_resolution.ptb_status,
            ptb_reason=ptb_resolution.reason,
            feature_status=feature_status,
            chainlink_status=chainlink_status,
            binance_hourly_status=binance_hourly_status,
            pipeline_stages=tuple(stages),
            up_fee_schedule=up_fee,
            down_fee_schedule=down_fee,
            diagnostic_directional_features=diagnostic_features,
            feature_integrity_comparison=feature_integrity_comparison,
            live_official_stream_ready=live_official_ready,
        )

    async def discover_market(
        self, bucket: MarketBucket, *, window_start: datetime
    ) -> MarketDiscovery:
        stages: list[BucketPipelineStage] = []
        discovery = await self._discover_market_with_stages(
            bucket, window_start=window_start, stages=stages
        )
        if discovery is None:
            raise MarketDataError(_first_failure_reason(stages) or "MARKET_NOT_AVAILABLE")
        return discovery

    async def _discover_market_with_stages(
        self,
        bucket: MarketBucket,
        *,
        window_start: datetime,
        stages: list[BucketPipelineStage],
    ) -> MarketDiscovery | None:
        slug = _slug(bucket, window_start)
        raw_event = await self._stage(
            stages,
            "GAMMA_FETCH",
            bucket,
            slug=slug,
            operation=lambda: self._transport.get_json(_EVENT_URL.format(slug=slug)),
        )
        if raw_event is None:
            return None
        raw_event_obj = self._stage_sync(
            stages,
            "GAMMA_PARSE",
            bucket,
            slug=slug,
            operation=lambda: _object(raw_event, "Gamma event"),
        )
        if raw_event_obj is None:
            return None
        discovery = self._stage_sync(
            stages,
            "GAMMA_PARSE",
            bucket,
            slug=slug,
            operation=lambda: self._parse_discovery(raw_event_obj, bucket),
        )
        if discovery is None:
            return None
        if not isinstance(discovery, MarketDiscovery):
            raise TypeError("parsed discovery must be MarketDiscovery")
        return discovery

    async def _stage(
        self,
        stages: list[BucketPipelineStage],
        stage: str,
        bucket: MarketBucket,
        *,
        slug: str,
        operation: Callable[[], Awaitable[Any]],
        discovery: MarketDiscovery | None = None,
    ) -> Any:
        del bucket, slug, discovery
        try:
            result = await operation()
        except Exception as exc:
            if not _is_expected_market_data_failure(exc):
                raise
            stages.append(_stage_record(stage, "FAIL", self._clock.utc_now(), error=exc))
            return None
        stages.append(_stage_record(stage, "PASS", self._clock.utc_now()))
        return result

    def _stage_sync(
        self,
        stages: list[BucketPipelineStage],
        stage: str,
        bucket: MarketBucket,
        *,
        slug: str,
        operation: Callable[[], Any],
        discovery: MarketDiscovery | None = None,
    ) -> Any:
        del bucket, slug, discovery
        try:
            result = operation()
        except Exception as exc:
            if not _is_expected_market_data_failure(exc):
                raise
            stages.append(_stage_record(stage, "FAIL", self._clock.utc_now(), error=exc))
            return None
        stages.append(_stage_record(stage, "PASS", self._clock.utc_now()))
        return result

    def _parse_discovery(
        self, raw_event: Mapping[str, object], bucket: MarketBucket
    ) -> MarketDiscovery:
        markets = _sequence(raw_event.get("markets"), "Gamma event markets")
        if len(markets) != 1:
            raise MarketDataSchemaError("canonical Gamma event must contain exactly one market")
        recv_ts = self._clock.utc_now()
        return parse_gamma_market_discovery(
            markets[0],
            event_id=_text(raw_event.get("id"), "Gamma event ID"),
            asset=bucket.asset,
            horizon=bucket.horizon,
            recv_ts=recv_ts,
            normalized_ts=self._clock.utc_now(),
            recv_monotonic_ns=self._clock.monotonic_ns(),
        )

    def _unavailable_state(
        self, bucket: MarketBucket, stages: Sequence[BucketPipelineStage], reason: str
    ) -> ShadowMarketState:
        failure = _first_failure_reason(stages) or reason
        return ShadowMarketState(
            bucket=bucket,
            discovery=None,
            up_book=None,
            down_book=None,
            fee_schedule=None,
            proxy_reference=None,
            official_reference=None,
            observed_at=self._clock.utc_now(),
            unavailable_reason=failure,
            ptb_status="PTB_UNAVAILABLE",
            ptb_reason=failure,
            feature_status="FEATURES_UNAVAILABLE",
            pipeline_stages=tuple(stages),
        )

    def _parse_book(self, raw: object) -> PolymarketBook:
        received = self._clock.utc_now()
        return parse_clob_book(
            raw,
            recv_ts=received,
            normalized_ts=self._clock.utc_now(),
            recv_monotonic_ns=self._clock.monotonic_ns(),
        )

    def _parse_fee_rate(
        self, raw: object, discovery: MarketDiscovery, side: OutcomeSide
    ) -> FeeSchedule:
        token_id = {token.outcome: token.token_id for token in discovery.market.tokens}[side]
        recv_ts = self._clock.utc_now()
        return parse_fee_rate(
            raw,
            condition_id=discovery.market.condition_id,
            token_id=token_id,
            expected_token_id=token_id,
            recv_ts=recv_ts,
            normalized_ts=self._clock.utc_now(),
            recv_monotonic_ns=self._clock.monotonic_ns(),
            dynamic_crypto_curve=discovery.market.horizon
            in {Horizon.FIVE_MINUTES, Horizon.FIFTEEN_MINUTES, Horizon.ONE_HOUR},
            market_category="crypto",
            effective_at=recv_ts,
            asset=discovery.market.asset,
            horizon=discovery.market.horizon,
        )

    def _parse_proxy_depth(
        self, market: Market, raw: object
    ) -> tuple[ProxyReference, CryptoTopOfBook]:
        payload = _object(raw, "Binance depth")
        now = self._clock.utc_now()
        depth_event = {
            "e": "depthUpdate",
            "E": int(now.timestamp() * 1000),
            "s": f"{market.asset.value}USDT",
            "U": _integer(payload.get("lastUpdateId"), "lastUpdateId"),
            "u": _integer(payload.get("lastUpdateId"), "lastUpdateId"),
            "b": _sequence(payload.get("bids"), "Binance bids"),
            "a": _sequence(payload.get("asks"), "Binance asks"),
        }
        top, _first_update = parse_depth_top(
            depth_event,
            asset=market.asset,
            recv_ts=now,
            normalized_ts=self._clock.utc_now(),
            recv_monotonic_ns=self._clock.monotonic_ns(),
        )
        mid = (top.bid_price + top.ask_price) / Decimal("2")
        proxy = ProxyReference(
            f"proxy:{market.condition_id}:{int(now.timestamp())}",
            market.market_id,
            market.asset,
            mid,
            "BINANCE_PUBLIC_DEPTH",
            top.lineage.source_ts or now,
            top.lineage.recv_ts,
            top.lineage.normalized_ts,
        )
        return proxy, top

    def _parse_latest_trade(self, market: Market, raw: object) -> CryptoTrade | None:
        trades = self._parse_rest_trades(market, raw)
        return trades[-1] if trades else None

    def _parse_rest_trades(self, market: Market, raw: object) -> tuple[CryptoTrade, ...]:
        rows = _sequence(raw, "Binance aggregate trades")
        if not rows:
            return ()
        recv_ts = self._clock.utc_now()
        normalized_ts = self._clock.utc_now()
        mono = self._clock.monotonic_ns()
        parsed: list[CryptoTrade] = []
        for item in rows:
            row = _object(item, "Binance aggregate trade")
            parsed.append(
                parse_rest_aggregate_trade(
                    row,
                    asset=market.asset,
                    recv_ts=recv_ts,
                    normalized_ts=normalized_ts,
                    recv_monotonic_ns=mono,
                )
            )
        return tuple(parsed)

    async def _resolve_ptb(
        self,
        discovery: MarketDiscovery,
        *,
        observed_at: datetime,
    ) -> PriceToBeatResolution:
        if self._official_ptb is None:
            return PriceToBeatResolution(None, None, "PTB_UNAVAILABLE", "OFFICIAL_SERVICE_ABSENT")
        return await self._official_ptb.resolve(discovery, observed_at=observed_at)

    def _live_official_reference(
        self,
        discovery: MarketDiscovery,
        *,
        observed_at: datetime,
        fallback: OfficialReference | None = None,
    ) -> OfficialReference | None:
        if self._official_ptb is not None:
            latest_fn = getattr(self._official_ptb, "latest_official_reference", None)
            if callable(latest_fn):
                live = latest_fn(discovery, observed_at=observed_at)
                if isinstance(live, OfficialReference):
                    return live
        if fallback is not None and not fallback.is_price_to_beat:
            return fallback
        return None

    def _build_directional_features(
        self,
        discovery: MarketDiscovery,
        proxy: ProxyReference,
        price_to_beat: PriceToBeatRecord | None,
        *,
        observed_at: datetime,
        official_reference: OfficialReference | None = None,
    ) -> tuple[FeatureVector | None, str, Mapping[str, object] | None]:
        if price_to_beat is None:
            return None, "OFFICIAL_PTB_UNAVAILABLE", None
        if self._feature_state is None:
            return None, "FEATURE_STATE_UNAVAILABLE", None
        result = self._feature_state.build_snapshot(
            asset=discovery.market.asset,
            current_reference=proxy,
            observed_at=observed_at,
        )
        if result.snapshot is None:
            return None, result.reason, result.diagnostics
        live_official = self._live_official_reference(
            discovery, observed_at=observed_at, fallback=official_reference
        )
        return (
            build_directional_features(
                discovery.market,
                price_to_beat,
                result.snapshot,
                generated_at=observed_at,
                feature_set_version=_DIRECTIONAL_FEATURE_SCHEMA_VERSION,
                official_reference=live_official,
            ),
            result.reason,
            result.diagnostics,
        )

    def _build_feature_integrity_comparison(
        self,
        discovery: MarketDiscovery,
        proxy: ProxyReference,
        price_to_beat: PriceToBeatRecord | None,
        *,
        observed_at: datetime,
        legacy_features: FeatureVector | None,
        legacy_status: str,
        legacy_diagnostics: Mapping[str, object] | None,
        official_reference: OfficialReference | None = None,
    ) -> tuple[FeatureVector | None, Mapping[str, object] | None]:
        if self._diagnostic_feature_state is None:
            return None, None
        diagnostic_features: FeatureVector | None = None
        diagnostic_status = "DIAGNOSTIC_FEATURES_UNAVAILABLE"
        diagnostic_diagnostics: Mapping[str, object] | None = None
        if price_to_beat is None:
            diagnostic_status = "OFFICIAL_PTB_UNAVAILABLE"
        else:
            result = self._diagnostic_feature_state.build_snapshot(
                asset=discovery.market.asset,
                current_reference=proxy,
                observed_at=observed_at,
            )
            diagnostic_status = result.reason
            diagnostic_diagnostics = result.diagnostics
            if result.snapshot is not None:
                live_official = self._live_official_reference(
                    discovery, observed_at=observed_at, fallback=official_reference
                )
                diagnostic_features = build_directional_features(
                    discovery.market,
                    price_to_beat,
                    result.snapshot,
                    generated_at=observed_at,
                    feature_set_version=_DIRECTIONAL_FEATURE_SCHEMA_VERSION,
                    official_reference=live_official,
                )
        return diagnostic_features, {
            "version": _DIRECTIONAL_TEMPORAL_COMPARATOR_VERSION,
            "production_feature_schema_version": _DIRECTIONAL_FEATURE_SCHEMA_VERSION,
            "diagnostic_feature_schema_version": _DIRECTIONAL_TEMPORAL_COMPARATOR_VERSION,
            "production_semantics": "source_identity_dedup",
            "diagnostic_semantics": "source_identity_dedup",
            "same_evaluation_timestamp": True,
            "counterfactual_execution": False,
            "legacy_feature_status": legacy_status,
            "diagnostic_feature_status": diagnostic_status,
            "legacy_diagnostics": dict(legacy_diagnostics or {}),
            "diagnostic_diagnostics": dict(diagnostic_diagnostics or {}),
            "feature_deltas": _feature_delta_payload(
                legacy_features, diagnostic_features
            ),
        }


class ShadowDaemon:
    """Persistent PAPER/SHADOW orchestrator; strategy modules remain side-effect free."""

    def __init__(
        self,
        *,
        data_client: ShadowDataClient,
        paper_repository: SQLitePaperRepository,
        shadow_repository: SQLiteShadowRepository,
        evidence_window: EvidenceWindow,
        report_dir: Path,
        directional_corpus_repository: SQLiteDirectionalCorpusRepository | None = None,
        settlement_service: PaperSettlementService | None = None,
        clock: SystemClock | None = None,
        poll_seconds: float = 5.0,
        settlement_interval_seconds: float = 0.0,
        model_artifact_dir: Path | None = None,
        promotion_store_path: Path | None = None,
        shadow_retention_hours: float | None = None,
        shadow_prune_interval_seconds: float = _SHADOW_EVIDENCE_PRUNE_INTERVAL_SECONDS,
    ) -> None:
        if poll_seconds <= 0:
            raise ValueError("poll_seconds must be positive")
        if settlement_interval_seconds < 0:
            raise ValueError("settlement_interval_seconds must be non-negative")
        if shadow_retention_hours is not None and (
            not math.isfinite(shadow_retention_hours) or shadow_retention_hours <= 0.0
        ):
            raise ValueError("shadow_retention_hours must be positive when configured")
        if not math.isfinite(shadow_prune_interval_seconds) or shadow_prune_interval_seconds < 0.0:
            raise ValueError("shadow_prune_interval_seconds must be non-negative")
        self._data_client = data_client
        self._paper_repository = paper_repository
        self._shadow_repository = shadow_repository
        self._evidence_window = evidence_window
        self._report_dir = report_dir
        self._directional_corpus_repository = directional_corpus_repository
        self._settlement_service = settlement_service
        self._clock = clock or SystemClock()
        self._poll_seconds = poll_seconds
        self._settlement_interval_seconds = settlement_interval_seconds
        self._shadow_retention_hours = shadow_retention_hours
        self._shadow_prune_interval_seconds = shadow_prune_interval_seconds
        self._model_artifact_dir = model_artifact_dir
        self._promotion_store_path = (
            promotion_store_path
            if promotion_store_path is not None
            else (
                model_artifact_dir / "promotions.json"
                if model_artifact_dir is not None
                else None
            )
        )
        self._last_settlement_at: datetime | None = None
        self._last_report_at: datetime | None = None
        self._last_prune_at: datetime | None = None
        self.reload_models()
        self._sol5m_frozen_challenger: P23FrozenChallenger | None = None

    def reload_models(self) -> None:
        """Load unified 12-bucket registry (preferring verified v2 5m artifacts) and promotions."""

        model_registry_started_monotonic = self._clock.monotonic_ns()
        _shadow_runtime_log(
            "PAPER_MODEL_REGISTRY_LOAD_START",
            window_id=self._evidence_window.window_id,
            corpus_configured=self._directional_corpus_repository is not None,
            artifact_dir=(
                None if self._model_artifact_dir is None else str(self._model_artifact_dir)
            ),
            promotion_store=(
                None if self._promotion_store_path is None else str(self._promotion_store_path)
            ),
            max_records_per_bucket=_PAPER_MODEL_MAX_TRAINING_RECORDS_PER_BUCKET,
        )
        self._paper_model_result = load_paper_registry_from_corpus(
            self._directional_corpus_repository,
            max_records_per_bucket=_PAPER_MODEL_MAX_TRAINING_RECORDS_PER_BUCKET,
            artifact_dir=self._model_artifact_dir,
        )
        self._registry = self._paper_model_result.registry
        self._promoted_models = load_promoted_models(
            self._promotion_store_path,
            registry=self._registry,
        )
        model_registry_elapsed_ms = (
            self._clock.monotonic_ns() - model_registry_started_monotonic
        ) / 1_000_000
        _shadow_runtime_log(
            "PAPER_MODEL_REGISTRY_LOAD_DONE",
            window_id=self._evidence_window.window_id,
            elapsed_ms=round(model_registry_elapsed_ms, 3),
            report_count=len(self._paper_model_result.reports),
            ready_bucket_count=sum(
                1 for item in self._paper_model_result.reports if item.state == "SHADOW_CANDIDATE"
            ),
            v2_artifact_bucket_count=sum(
                1
                for item in self._paper_model_result.reports
                if item.artifact_source == "FIVE_MIN_V2_ARTIFACT"
                and item.state == "SHADOW_CANDIDATE"
            ),
            promoted_paper_bucket_count=sum(
                1 for item in self._promoted_models.values() if item.paper_execution_allowed
            ),
        )

    async def run_once(self) -> ShadowCycleResult:
        cycle_started_at = self._clock.utc_now()
        cycle_id = f"shadow-cycle:{int(cycle_started_at.timestamp() * 1000)}"
        _shadow_runtime_log(
            "REAL_SHADOW_CYCLE_START",
            cycle_id=cycle_id,
            window_id=self._evidence_window.window_id,
            cycle_started_at=cycle_started_at.isoformat(),
        )
        settlement_payload: dict[str, object] = {}
        settlement_due = (
            self._settlement_interval_seconds <= 0
            or self._last_settlement_at is None
            or (cycle_started_at - self._last_settlement_at).total_seconds()
            >= self._settlement_interval_seconds
        )
        if self._settlement_service is not None and settlement_due:
            self._last_settlement_at = cycle_started_at
            settlement_started_monotonic = self._clock.monotonic_ns()
            _shadow_runtime_log(
                "PAPER_SETTLEMENT_SCAN_START",
                cycle_id=cycle_id,
                window_id=self._evidence_window.window_id,
                timeout_seconds=_PAPER_SETTLEMENT_SCAN_TIMEOUT_SECONDS,
            )
            try:
                settlement_payload = await asyncio.wait_for(
                    self._settlement_service.run_once(),
                    timeout=_PAPER_SETTLEMENT_SCAN_TIMEOUT_SECONDS,
                )
            except TimeoutError:
                settlement_payload = {
                    "status": "SETTLEMENT_SCAN_TIMEOUT",
                    "reason": "PAPER_SETTLEMENT_SCAN_TIMEOUT",
                    "timeout_seconds": _PAPER_SETTLEMENT_SCAN_TIMEOUT_SECONDS,
                    "checked_trades": 0,
                    "completed": 0,
                    "pending": 0,
                    "blocked": 0,
                    "last_error": "PAPER_SETTLEMENT_SCAN_TIMEOUT",
                }
            settlement_elapsed_ms = (
                self._clock.monotonic_ns() - settlement_started_monotonic
            ) / 1_000_000
            _shadow_runtime_log(
                "PAPER_SETTLEMENT_SCAN_DONE",
                cycle_id=cycle_id,
                window_id=self._evidence_window.window_id,
                elapsed_ms=round(settlement_elapsed_ms, 3),
                status=settlement_payload.get("status"),
                checked_trades=settlement_payload.get("checked_trades"),
                pending=settlement_payload.get("pending"),
                completed=settlement_payload.get("completed"),
                blocked=settlement_payload.get("blocked"),
                last_error=settlement_payload.get("last_error"),
            )
            settlement_appended = self._append_shadow_event(
                event_id=f"{self._evidence_window.window_id}:{cycle_id}:settlement",
                window_id=self._evidence_window.window_id,
                event_type="PAPER_SETTLEMENT_SCAN",
                bucket_key=None,
                payload=settlement_payload,
                observed_at=self._clock.utc_now(),
            )
            _shadow_runtime_log(
                "PAPER_SETTLEMENT_SCAN_APPEND_DONE",
                cycle_id=cycle_id,
                window_id=self._evidence_window.window_id,
                appended=settlement_appended,
            )
        market_selection_at = self._clock.utc_now()
        prepare_cycle = getattr(self._data_client, "prepare_cycle", None)
        if callable(prepare_cycle):
            await prepare_cycle(now=market_selection_at)
        bucket_started_monotonic = self._clock.monotonic_ns()
        _shadow_runtime_log(
            "BUCKET_COLLECTION_START",
            cycle_id=cycle_id,
            window_id=self._evidence_window.window_id,
            bucket_count=len(SUPPORTED_MARKET_BUCKETS),
            timeout_seconds=_BUCKET_COLLECTION_TIMEOUT_SECONDS,
            market_selection_at=market_selection_at.isoformat(),
        )
        collected = await asyncio.gather(
            *(
                asyncio.wait_for(
                    self._data_client.collect_bucket(bucket, now=market_selection_at),
                    timeout=_BUCKET_COLLECTION_TIMEOUT_SECONDS,
                )
                for bucket in SUPPORTED_MARKET_BUCKETS
            ),
            return_exceptions=True,
        )
        bucket_elapsed_ms = (self._clock.monotonic_ns() - bucket_started_monotonic) / 1_000_000
        collection_failures = sum(isinstance(item, Exception) for item in collected)
        _shadow_runtime_log(
            "BUCKET_COLLECTION_DONE",
            cycle_id=cycle_id,
            window_id=self._evidence_window.window_id,
            elapsed_ms=round(bucket_elapsed_ms, 3),
            bucket_count=len(collected),
            exception_count=collection_failures,
        )
        states: list[ShadowMarketState] = []
        for bucket, item in zip(SUPPORTED_MARKET_BUCKETS, collected, strict=True):
            if isinstance(item, Exception):
                if not _is_expected_market_data_failure(item):
                    raise item
                observed_at = self._clock.utc_now()
                reason = _stage_failure_reason("COLLECT_BUCKET", item)
                states.append(
                    ShadowMarketState(
                        bucket=bucket,
                        discovery=None,
                        up_book=None,
                        down_book=None,
                        fee_schedule=None,
                        proxy_reference=None,
                        official_reference=None,
                        observed_at=observed_at,
                        unavailable_reason=reason,
                        ptb_status="PTB_UNAVAILABLE",
                        ptb_reason=reason,
                        feature_status=reason,
                        pipeline_stages=(
                            _stage_record(
                                "COLLECT_BUCKET",
                                "FAIL",
                                observed_at,
                                error=item,
                            ),
                        ),
                    )
                )
                continue
            if not isinstance(item, ShadowMarketState):
                raise RuntimeError("collect_bucket returned an invalid shadow market state")
            states.append(item)
        evaluation_started_monotonic = self._clock.monotonic_ns()
        _shadow_runtime_log(
            "REAL_SHADOW_CYCLE_EVALUATION_START",
            cycle_id=cycle_id,
            window_id=self._evidence_window.window_id,
            state_count=len(states),
        )
        result = self._evaluate_cycle(cycle_id, cycle_started_at, states)
        evaluation_elapsed_ms = (
            self._clock.monotonic_ns() - evaluation_started_monotonic
        ) / 1_000_000
        _shadow_runtime_log(
            "REAL_SHADOW_CYCLE_EVALUATION_DONE",
            cycle_id=cycle_id,
            window_id=self._evidence_window.window_id,
            elapsed_ms=round(evaluation_elapsed_ms, 3),
            markets_discovered=result.markets_discovered,
            strategy_evaluations=result.strategy_evaluations,
            paper_trades=result.paper_trades,
        )
        completed_at = self._clock.utc_now()
        cycle_appended = self._append_shadow_event(
            event_id=f"{self._evidence_window.window_id}:{cycle_id}",
            window_id=self._evidence_window.window_id,
            event_type="REAL_SHADOW_CYCLE",
            bucket_key=None,
            payload=result.as_dict()
            | {
                "settlement": settlement_payload,
                "cycle_started_at": cycle_started_at.isoformat(),
                "market_selection_at": market_selection_at.isoformat(),
                "completed_at": completed_at.isoformat(),
            },
            observed_at=completed_at,
        )
        _shadow_runtime_log(
            "REAL_SHADOW_CYCLE_APPEND_DONE",
            cycle_id=cycle_id,
            window_id=self._evidence_window.window_id,
            appended=cycle_appended,
        )
        report_due = (
            self._settlement_interval_seconds <= 0
            or self._last_report_at is None
            or (completed_at - self._last_report_at).total_seconds()
            >= self._settlement_interval_seconds
        )
        if report_due:
            self._last_report_at = completed_at
            write_reports(
                build_shadow_summary(
                    evidence_window=self._evidence_window, generated_at=completed_at
                ),
                self._report_dir,
            )
        if self._shadow_retention_hours is not None:
            if self._last_prune_at is None and self._shadow_prune_interval_seconds > 0.0:
                self._last_prune_at = completed_at
            prune_due = self._shadow_prune_interval_seconds <= 0.0 or (
                self._last_prune_at is not None
                and (completed_at - self._last_prune_at).total_seconds()
                >= self._shadow_prune_interval_seconds
            )
            if prune_due:
                self._last_prune_at = completed_at
                cutoff = completed_at - timedelta(hours=self._shadow_retention_hours)
                try:
                    deleted = self._shadow_repository.prune_old_events(older_than=cutoff)
                except ShadowStorageBusy as exc:
                    _shadow_runtime_log(
                        "SHADOW_EVIDENCE_PRUNE_BUSY",
                        window_id=self._evidence_window.window_id,
                        cutoff=cutoff.isoformat(),
                        error=str(exc),
                    )
                else:
                    if deleted > 0:
                        _shadow_runtime_log(
                            "SHADOW_EVIDENCE_PRUNED",
                            window_id=self._evidence_window.window_id,
                            cutoff=cutoff.isoformat(),
                            retention_hours=self._shadow_retention_hours,
                            deleted_rows=deleted,
                        )
        _shadow_runtime_log(
            "REAL_SHADOW_CYCLE_DONE",
            cycle_id=cycle_id,
            window_id=self._evidence_window.window_id,
            completed_at=completed_at.isoformat(),
        )
        return result

    async def run_forever(self, stop_event: asyncio.Event) -> None:
        while not stop_event.is_set():
            await self.run_once()
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=self._poll_seconds)
            except TimeoutError:
                continue

    def _evaluate_cycle(
        self,
        cycle_id: str,
        started_at: datetime,
        states: Sequence[ShadowMarketState],
    ) -> ShadowCycleResult:
        markets_discovered = 0
        proxy_observations = 0
        official_observations = 0
        book_observations = 0
        strategy_evaluations = 0
        abstain_records = 0
        paper_trades = 0
        for state in states:
            bucket_key = f"{state.bucket.asset.value}-{state.bucket.horizon.value}"
            pipeline_recorded = self._record_pipeline_state(state, cycle_id=cycle_id)
            if not pipeline_recorded:
                abstain_records += self._record_abstain(
                    state,
                    cycle_id=cycle_id,
                    strategy=StrategyKind.DIRECTIONAL_EDGE,
                    reason="SHADOW_STORAGE_DEGRADED",
                    payload={"bucket": bucket_key, "storage_status": "STORAGE_BUSY"},
                )
                continue
            if state.discovery is None:
                abstain_records += self._record_abstain(
                    state,
                    cycle_id=cycle_id,
                    strategy=StrategyKind.DIRECTIONAL_EDGE,
                    reason=state.unavailable_reason or "MARKET_NOT_AVAILABLE",
                    payload={"bucket": bucket_key},
                )
                continue
            markets_discovered += 1
            if state.proxy_reference is not None:
                proxy_observations += 1
            if state.official_reference is not None:
                official_observations += 1
            if state.up_book is not None and state.down_book is not None:
                book_observations += 2
            if state.unavailable_reason in {
                "MARKET_WINDOW_NOT_STARTED",
                "MARKET_WINDOW_EXPIRED",
            }:
                abstain_payload = {
                    "bucket": bucket_key,
                    "market_id": state.discovery.market.market_id,
                    "condition_id": state.discovery.market.condition_id,
                    "window_start": state.discovery.market.window_start.isoformat(),
                    "window_end": state.discovery.market.window_end.isoformat(),
                    "evaluation_at": state.observed_at.isoformat(),
                    "label": _PAPER_LABEL,
                }
                abstain_records += self._record_abstain(
                    state,
                    cycle_id=cycle_id,
                    strategy=StrategyKind.DIRECTIONAL_EDGE,
                    reason=state.unavailable_reason,
                    payload=abstain_payload,
                )
                abstain_records += self._record_abstain(
                    state,
                    cycle_id=cycle_id,
                    strategy=StrategyKind.STRUCTURAL_ARBITRAGE,
                    reason=state.unavailable_reason,
                    payload=abstain_payload,
                )
                continue
            strategy_evaluations += 1
            directional_abstains, directional_trade = self._evaluate_directional(
                state, cycle_id=cycle_id
            )
            abstain_records += directional_abstains
            if directional_trade:
                paper_trades += 1
            structural_trade = self._evaluate_structural(state, cycle_id=cycle_id)
            strategy_evaluations += 2
            if structural_trade:
                paper_trades += 1
            else:
                abstain_records += 1
        return ShadowCycleResult(
            cycle_id,
            started_at,
            markets_discovered,
            proxy_observations,
            official_observations,
            book_observations,
            strategy_evaluations,
            abstain_records,
            paper_trades,
        )

    def _record_pipeline_state(self, state: ShadowMarketState, *, cycle_id: str) -> bool:
        market = state.discovery.market if state.discovery is not None else None
        payload = _pipeline_payload(state)
        condition_id = market.condition_id if market is not None else "UNAVAILABLE"
        return self._append_shadow_event(
            event_id=(
                f"{cycle_id}:{state.bucket.asset.value}:{state.bucket.horizon.value}:"
                f"{condition_id}:pipeline"
            ),
            window_id=self._evidence_window.window_id,
            event_type="MARKET_DATA_PIPELINE",
            bucket_key=f"{state.bucket.asset.value}-{state.bucket.horizon.value}",
            payload=payload,
            observed_at=state.observed_at,
        )

    def _append_shadow_event(
        self,
        *,
        event_id: str,
        window_id: str,
        event_type: str,
        bucket_key: str | None,
        payload: Mapping[str, object],
        observed_at: datetime,
    ) -> bool:
        try:
            self._shadow_repository.append_event(
                event_id=event_id,
                window_id=window_id,
                event_type=event_type,
                bucket_key=bucket_key,
                payload=payload,
                observed_at=observed_at,
            )
        except ShadowStorageBusy as exc:
            _shadow_runtime_log(
                "SHADOW_EVENT_STORAGE_BUSY",
                event_type=event_type,
                event_id=event_id,
                window_id=window_id,
                bucket_key=bucket_key,
                observed_at=observed_at.isoformat(),
                error=str(exc),
            )
            return False
        return True

    def _evaluate_directional(self, state: ShadowMarketState, *, cycle_id: str) -> tuple[int, bool]:
        assert state.discovery is not None
        model_status = self._shadow_model_status(state)
        corpus_count = 0
        if self._directional_corpus_repository is not None:
            corpus_count = self._directional_corpus_repository.count(
                asset=state.bucket.asset, horizon=state.bucket.horizon
            )
        ptb_status = state.ptb_status
        up_pricing, down_pricing, pricing_status = self._directional_pricing(state)
        forecast, calibration, forecast_status = self._directional_forecast(
            state, model_status=model_status
        )
        bucket_state = self._registry.state_for(state.bucket)
        v2_artifact = bucket_state.v2_artifact
        if v2_artifact is not None:
            directional_policy = DirectionalPolicy(
                minimum_net_edge=Decimal(str(v2_artifact.min_net_edge)),
                uncertainty_buffer=Decimal(str(v2_artifact.uncertainty_buffer)),
                minimum_signal_stability=Decimal("0.70"),
                maximum_flip_rate=Decimal("0.20"),
                max_forecast_age=timedelta(seconds=5),
                target_checkpoint_seconds=Decimal(str(v2_artifact.selected_checkpoint)),
                checkpoint_tolerance_seconds=Decimal(
                    str(v2_artifact.checkpoint_tolerance_seconds)
                ),
            )
        else:
            directional_policy = DirectionalPolicy(
                minimum_net_edge=Decimal("0.03"),
                uncertainty_buffer=Decimal("0.01"),
                minimum_signal_stability=Decimal("0.70"),
                maximum_flip_rate=Decimal("0.20"),
                max_forecast_age=timedelta(seconds=5),
            )
        assessment = assess_directional_edge(
            state.discovery.market,
            state.price_to_beat,
            state.directional_features,
            forecast,
            calibration,
            up_pricing,
            down_pricing,
            observed_at=state.observed_at,
            policy=directional_policy,
        )
        feature_integrity_comparison = dict(state.feature_integrity_comparison or {})
        if feature_integrity_comparison:
            feature_integrity_comparison["decision_impact"] = (
                self._diagnostic_decision_impact(
                    state,
                    model_status=model_status,
                    directional_policy=directional_policy,
                    legacy_assessment=assessment,
                    legacy_forecast=forecast,
                    up_pricing=up_pricing,
                    down_pricing=down_pricing,
                )
            )
        trade_recorded = False
        directional_execution: dict[str, object] = {}
        execution_abstains = 0
        governance = directional_paper_governance_decision(
            state.bucket, forecast, self._promoted_models
        )
        if assessment.action is DecisionAction.TRADE:
            if governance.paper_execution_allowed:
                trade_recorded, directional_execution, execution_abstains = (
                    self._execute_directional_paper(
                        state,
                        cycle_id=cycle_id,
                        assessment=assessment,
                        up_pricing=up_pricing,
                        down_pricing=down_pricing,
                        forecast=forecast,
                        calibration_version=calibration.calibration_version
                        if calibration is not None
                        else None,
                        uncertainty_buffer=directional_policy.uncertainty_buffer,
                        governance=governance,
                        v2_artifact=v2_artifact,
                        directional_policy=directional_policy,
                    )
                )
            else:
                directional_execution = {
                    "router_status": governance.reason,
                    "model_governance_state": governance.state.value,
                    "execution_permission": governance.execution_permission.value,
                    "promotion_id": governance.promotion_id,
                    "governance_rejection_reason": governance.reason,
                    "real_order_submission": False,
                }
                execution_abstains = self._record_abstain(
                    state,
                    cycle_id=cycle_id,
                    strategy=StrategyKind.DIRECTIONAL_EDGE,
                    reason=governance.reason,
                    payload={
                        "market_id": assessment.market_id,
                        "candidate_id": None
                        if assessment.candidate is None
                        else assessment.candidate.candidate_id,
                        "label": _PAPER_LABEL,
                        "model_version": None if forecast is None else forecast.model_version,
                        "calibration_version": None
                        if calibration is None
                        else calibration.calibration_version,
                        **governance.as_dict(),
                    },
                )
        decision_audit = build_directional_decision_audit(
            state.discovery.market,
            state.price_to_beat,
            state.directional_features,
            forecast,
            calibration,
            up_pricing,
            down_pricing,
            observed_at=state.observed_at,
            policy=directional_policy,
            assessment=assessment,
            temporal_diagnostics=state.feature_diagnostics,
            pricing_status=pricing_status,
            directional_execution=directional_execution,
        )
        self._append_shadow_event(
            event_id=f"{cycle_id}:{state.discovery.market.condition_id}:directional",
            window_id=self._evidence_window.window_id,
            event_type="STRATEGY_EVALUATION",
            bucket_key=f"{state.bucket.asset.value}-{state.bucket.horizon.value}",
            payload={
                "strategy": StrategyKind.DIRECTIONAL_EDGE.value,
                "action": assessment.action.value,
                "reason": assessment.reason,
                "stage": "DIRECTIONAL_RUNTIME",
                "bucket": f"{state.bucket.asset.value}-{state.bucket.horizon.value}",
                "official_status": "OFFICIAL_REFERENCE_UNAVAILABLE"
                if state.official_reference is None
                else "OFFICIAL_REFERENCE_READY",
                "proxy_status": (
                    "PROXY_READY" if state.proxy_reference is not None else "PROXY_UNAVAILABLE"
                ),
                "ptb_status": ptb_status,
                "ptb_reason": state.ptb_reason,
                "ptb_value": str(state.price_to_beat.value)
                if state.price_to_beat is not None
                else None,
                "ptb_effective_time": state.price_to_beat.reference.effective_ts.isoformat()
                if state.price_to_beat is not None
                else None,
                "feature_status": state.feature_status,
                "model_state": forecast_status["model_state"],
                "model_reason": forecast_status["model_reason"],
                "model_version": forecast.model_version if forecast is not None else None,
                "model_artifact_checksum": forecast_status.get("model_artifact_checksum"),
                "model_family": forecast_status.get("model_family"),
                "calibration_state": forecast_status["calibration_state"],
                "calibration_version": calibration.calibration_version
                if calibration is not None
                else None,
                "p_up": str(forecast.p_up) if forecast is not None else None,
                "p_down": str(forecast.p_down) if forecast is not None else None,
                "selected_side": assessment.selected_side.value
                if assessment.selected_side is not None
                else None,
                "selected_probability": str(assessment.selected_probability)
                if assessment.selected_probability is not None
                else None,
                "executable_cost": str(assessment.executable_cost)
                if assessment.executable_cost is not None
                else None,
                "executable_up_cost": _pricing_cost_payload(up_pricing),
                "executable_down_cost": _pricing_cost_payload(down_pricing),
                "net_edge": str(assessment.net_edge) if assessment.net_edge is not None else None,
                "pricing_status": pricing_status,
                "decision_audit": decision_audit,
                "feature_integrity_comparison": feature_integrity_comparison or None,
                "directional_execution": directional_execution,
                "chainlink": dict(state.chainlink_status or {}),
                "binance_hourly": dict(state.binance_hourly_status or {}),
                "corpus_sample_count": corpus_count,
                "training_report": self._paper_model_result.report_for(state.bucket).as_dict(),
                "model_governance_state": governance.state.value,
                "execution_permission": governance.execution_permission.value,
                "promotion_id": governance.promotion_id,
                "governance_rejection_reason": governance.reason
                if not governance.paper_execution_allowed
                else None,
                "real_order_submission": False,
            },
            observed_at=state.observed_at,
        )
        self._save_directional_corpus_placeholder(
            state,
            cycle_id=cycle_id,
            reason=assessment.reason,
            model_status=model_status,
            up_pricing=up_pricing,
            down_pricing=down_pricing,
            pricing_status=pricing_status,
        )
        self._save_sol5m_prospective_evidence(
            state,
            cycle_id=cycle_id,
            up_pricing=up_pricing,
            down_pricing=down_pricing,
            directional_pricing_status=pricing_status,
        )
        if assessment.action is DecisionAction.ABSTAIN:
            abstains = self._record_abstain(
                state,
                cycle_id=cycle_id,
                strategy=StrategyKind.DIRECTIONAL_EDGE,
                reason=assessment.reason,
                payload={
                    "market_id": assessment.market_id,
                    "label": _PAPER_LABEL,
                    "ptb_status": ptb_status,
                    "ptb_reason": state.ptb_reason,
                    "feature_status": state.feature_status,
                    "model_state": forecast_status["model_state"],
                    "model_version": forecast.model_version if forecast is not None else None,
                    "calibration_state": forecast_status["calibration_state"],
                    "pricing_status": pricing_status,
                    "corpus_sample_count": corpus_count,
                    "net_edge": str(assessment.net_edge)
                    if assessment.net_edge is not None
                    else None,
                },
            )
            return abstains, False
        return execution_abstains, trade_recorded

    def _directional_forecast(
        self,
        state: ShadowMarketState,
        *,
        model_status: ShadowBucketModelStatus,
    ) -> tuple[ProbabilityForecast | None, CalibrationReadiness | None, dict[str, object]]:
        return self._directional_forecast_for_features(
            state,
            state.directional_features,
            model_status=model_status,
        )

    def _directional_forecast_for_features(
        self,
        state: ShadowMarketState,
        features: FeatureVector | None,
        *,
        model_status: ShadowBucketModelStatus,
    ) -> tuple[ProbabilityForecast | None, CalibrationReadiness | None, dict[str, object]]:
        bucket_state = self._registry.state_for(state.bucket)
        readiness = bucket_state.readiness
        report = self._paper_model_result.report_for(state.bucket)
        if features is None:
            return (
                None,
                readiness,
                {
                    "model_state": model_status.state.value,
                    "model_reason": "FEATURES_UNAVAILABLE",
                    "calibration_state": "CALIBRATION_NOT_READY",
                },
            )
        if readiness.ready:
            try:
                forecast = self._registry.forecast(
                    features, generated_at=state.observed_at
                )
                v2_artifact = bucket_state.v2_artifact
                return (
                    forecast,
                    readiness,
                    {
                        "model_state": ShadowModelState.SHADOW_CANDIDATE.value,
                        "model_reason": (
                            "FIVE_MIN_V2_ARTIFACT_READY"
                            if v2_artifact is not None
                            else "PAPER_BUCKET_MODEL_READY"
                        ),
                        "calibration_state": "CALIBRATION_READY",
                        "model_artifact_checksum": (
                            None if v2_artifact is None else v2_artifact.artifact_checksum
                        ),
                        "model_family": (
                            None if v2_artifact is None else v2_artifact.model_family
                        ),
                    },
                )
            except Exception as exc:
                return (
                    None,
                    readiness,
                    {
                        "model_state": ShadowModelState.REJECTED.value,
                        "model_reason": f"PAPER_MODEL_FORECAST_FAILED:{type(exc).__name__}",
                        "calibration_state": "CALIBRATION_NOT_READY",
                    },
                )
        if APP_MODE == "PAPER":
            forecast, baseline_readiness = paper_research_baseline_forecast(
                features,
                generated_at=state.observed_at,
            )
            return (
                forecast,
                baseline_readiness,
                {
                    "model_state": PAPER_RESEARCH_BASELINE_MODEL_VERSION,
                    "model_reason": report.reason,
                    "calibration_state": "PAPER_RESEARCH_BASELINE_UNPROMOTABLE",
                },
            )
        return (
            None,
            readiness,
            {
                "model_state": model_status.state.value,
                "model_reason": model_status.reason,
                "calibration_state": "CALIBRATION_NOT_READY",
            },
        )

    def _diagnostic_decision_impact(
        self,
        state: ShadowMarketState,
        *,
        model_status: ShadowBucketModelStatus,
        directional_policy: DirectionalPolicy,
        legacy_assessment: DirectionalAssessment,
        legacy_forecast: ProbabilityForecast | None,
        up_pricing: DepthSimulation | None,
        down_pricing: DepthSimulation | None,
    ) -> dict[str, object]:
        if state.discovery is None:
            return {
                "evaluated": False,
                "reason": "MARKET_UNAVAILABLE",
                "counterfactual_trades_executed": False,
            }
        diagnostic_features = state.diagnostic_directional_features
        if diagnostic_features is None:
            return {
                "evaluated": False,
                "reason": "DIAGNOSTIC_FEATURES_UNAVAILABLE",
                "counterfactual_trades_executed": False,
            }
        diagnostic_forecast, diagnostic_calibration, diagnostic_forecast_status = (
            self._directional_forecast_for_features(
                state,
                diagnostic_features,
                model_status=model_status,
            )
        )
        diagnostic_assessment = assess_directional_edge(
            state.discovery.market,
            state.price_to_beat,
            diagnostic_features,
            diagnostic_forecast,
            diagnostic_calibration,
            up_pricing,
            down_pricing,
            observed_at=state.observed_at,
            policy=directional_policy,
        )
        legacy_trade_candidate = legacy_assessment.action is DecisionAction.TRADE
        diagnostic_trade_candidate = diagnostic_assessment.action is DecisionAction.TRADE
        return {
            "evaluated": True,
            "same_decision": legacy_assessment.action is diagnostic_assessment.action
            and legacy_assessment.reason == diagnostic_assessment.reason,
            "legacy_action": legacy_assessment.action.value,
            "diagnostic_action": diagnostic_assessment.action.value,
            "legacy_reason": legacy_assessment.reason,
            "diagnostic_reason": diagnostic_assessment.reason,
            "legacy_model_version": None
            if legacy_forecast is None
            else legacy_forecast.model_version,
            "diagnostic_model_version": None
            if diagnostic_forecast is None
            else diagnostic_forecast.model_version,
            "diagnostic_model_state": diagnostic_forecast_status["model_state"],
            "diagnostic_calibration_state": diagnostic_forecast_status[
                "calibration_state"
            ],
            "signal_unstable_changed": _reason_changed(
                legacy_assessment.reason,
                diagnostic_assessment.reason,
                "SIGNAL_UNSTABLE",
            ),
            "flip_rate_too_high_changed": _reason_changed(
                legacy_assessment.reason,
                diagnostic_assessment.reason,
                "FLIP_RATE_TOO_HIGH",
            ),
            "abstain_to_trade_candidate": (
                not legacy_trade_candidate and diagnostic_trade_candidate
            ),
            "trade_candidate_to_abstain": (
                legacy_trade_candidate and not diagnostic_trade_candidate
            ),
            "counterfactual_trades_executed": False,
        }

    def _execute_directional_paper(
        self,
        state: ShadowMarketState,
        *,
        cycle_id: str,
        assessment: DirectionalAssessment,
        up_pricing: DepthSimulation | None,
        down_pricing: DepthSimulation | None,
        forecast: ProbabilityForecast | None,
        calibration_version: str | None,
        uncertainty_buffer: Decimal = Decimal("0.01"),
        governance: ModelGovernanceDecision | None = None,
        v2_artifact: FiveMinRuntimeArtifact | None = None,
        directional_policy: DirectionalPolicy | None = None,
    ) -> tuple[bool, dict[str, object], int]:
        assert state.discovery is not None
        market = state.discovery.market
        token_ids = tuple(token.token_id for token in market.tokens)
        entry_checked_at = self._clock.utc_now()
        market_lifecycle_reason = _market_lifecycle_reason(market, entry_checked_at)
        if market_lifecycle_reason is not None:
            abstains = self._record_abstain(
                state,
                cycle_id=cycle_id,
                strategy=StrategyKind.DIRECTIONAL_EDGE,
                reason=market_lifecycle_reason,
                payload={
                    "condition_id": market.condition_id,
                    "entry_checked_at": entry_checked_at.isoformat(),
                    "label": _PAPER_LABEL,
                },
            )
            return False, {"router_status": market_lifecycle_reason}, abstains
        candidate = assessment.candidate
        selected_side = assessment.selected_side
        if not isinstance(candidate, StrategyCandidate) or not isinstance(
            selected_side, OutcomeSide
        ):
            raise RuntimeError("directional TRADE assessment did not carry a candidate")
        # F05: Reject candidates already expired by the real entry wall clock.
        if entry_checked_at > candidate.expires_at:
            abstains = self._record_abstain(
                state,
                cycle_id=cycle_id,
                strategy=StrategyKind.DIRECTIONAL_EDGE,
                reason="CANDIDATE_EXPIRED_BEFORE_ENTRY",
                payload={
                    "candidate_id": candidate.candidate_id,
                    "observed_at": state.observed_at.isoformat(),
                    "entry_checked_at": entry_checked_at.isoformat(),
                    "expires_at": candidate.expires_at.isoformat(),
                    "label": _PAPER_LABEL,
                },
            )
            return False, {"router_status": "CANDIDATE_EXPIRED_BEFORE_ENTRY"}, abstains
        pricing = up_pricing if selected_side is OutcomeSide.UP else down_pricing
        if pricing is None or pricing.vwap is None or pricing.worst_price is None:
            raise RuntimeError("directional TRADE assessment did not carry executable pricing")
        selected_book = state.up_book if selected_side is OutcomeSide.UP else state.down_book
        selected_fee = (
            (state.up_fee_schedule if selected_side is OutcomeSide.UP else state.down_fee_schedule)
            or state.fee_schedule
        )
        if selected_book is None or selected_fee is None:
            abstains = self._record_abstain(
                state,
                cycle_id=cycle_id,
                strategy=StrategyKind.DIRECTIONAL_EDGE,
                reason="BOOK_OR_FEE_UNAVAILABLE_AT_ENTRY",
                payload={
                    "candidate_id": candidate.candidate_id,
                    "entry_checked_at": entry_checked_at.isoformat(),
                    "label": _PAPER_LABEL,
                },
            )
            return False, {"router_status": "BOOK_OR_FEE_UNAVAILABLE_AT_ENTRY"}, abstains
        if (
            directional_policy is not None
            and directional_policy.target_checkpoint_seconds is not None
            and directional_policy.checkpoint_tolerance_seconds is not None
        ):
            entry_tte = Decimal(str((market.window_end - entry_checked_at).total_seconds()))
            if (
                abs(entry_tte - directional_policy.target_checkpoint_seconds)
                > directional_policy.checkpoint_tolerance_seconds
            ):
                abstains = self._record_abstain(
                    state,
                    cycle_id=cycle_id,
                    strategy=StrategyKind.DIRECTIONAL_EDGE,
                    reason="CHECKPOINT_WINDOW_MISMATCH_AT_ENTRY",
                    payload={
                        "candidate_id": candidate.candidate_id,
                        "entry_checked_at": entry_checked_at.isoformat(),
                        "entry_tte_seconds": str(entry_tte),
                        "target_checkpoint_seconds": str(
                            directional_policy.target_checkpoint_seconds
                        ),
                        "checkpoint_tolerance_seconds": str(
                            directional_policy.checkpoint_tolerance_seconds
                        ),
                        "label": _PAPER_LABEL,
                    },
                )
                return False, {"router_status": "CHECKPOINT_WINDOW_MISMATCH_AT_ENTRY"}, abstains
        entry_pricing_policy = PricingPolicy(
            max_book_age=_RISK_MAX_BOOK_AGE,
            max_fee_age=timedelta(seconds=30),
            slippage_buffer_bps=Decimal("10"),
            fee_buffer_bps=Decimal("500"),
        )
        # F05: Verify book and fee freshness at real entry time before risking capital.
        try:
            pricing = simulate_depth(
                selected_book,
                selected_fee,
                side=OrderSide.BUY,
                requested_quantity=pricing.requested_quantity,
                limit_price=Decimal("1"),
                role=LiquidityRole.TAKER,
                observed_at=entry_checked_at,
                policy=entry_pricing_policy,
            )
        except PricingUnavailableError as exc:
            abstains = self._record_abstain(
                state,
                cycle_id=cycle_id,
                strategy=StrategyKind.DIRECTIONAL_EDGE,
                reason="STALE_BOOK_OR_FEE_AT_ENTRY",
                payload={
                    "candidate_id": candidate.candidate_id,
                    "entry_checked_at": entry_checked_at.isoformat(),
                    "error": _safe_error_text(exc),
                    "label": _PAPER_LABEL,
                },
            )
            return False, {"router_status": "STALE_BOOK_OR_FEE_AT_ENTRY"}, abstains
        if (
            pricing.fill_fraction != Decimal("1")
            or pricing.all_in_cost_per_share is None
            or pricing.vwap is None
            or pricing.worst_price is None
        ):
            abstains = self._record_abstain(
                state,
                cycle_id=cycle_id,
                strategy=StrategyKind.DIRECTIONAL_EDGE,
                reason="EXECUTABLE_PRICE_UNAVAILABLE_AT_ENTRY",
                payload={
                    "candidate_id": candidate.candidate_id,
                    "entry_checked_at": entry_checked_at.isoformat(),
                    "fill_fraction": str(pricing.fill_fraction),
                    "label": _PAPER_LABEL,
                },
            )
            return False, {"router_status": "EXECUTABLE_PRICE_UNAVAILABLE_AT_ENTRY"}, abstains

        token_ids = tuple(token.token_id for token in market.tokens)
        if market.condition_id in self._active_directional_conditions(entry_checked_at):
            abstains = self._record_abstain(
                state,
                cycle_id=cycle_id,
                strategy=StrategyKind.DIRECTIONAL_EDGE,
                reason="DIRECTIONAL_POSITION_ALREADY_OPEN",
                payload={"condition_id": market.condition_id, "label": _PAPER_LABEL},
            )
            return (
                False,
                {"router_status": "DIRECTIONAL_POSITION_ALREADY_OPEN"},
                abstains,
            )
        paper_summary = self._paper_repository.summary(now=entry_checked_at)
        open_directional_trades = self._paper_repository.trades(
            strategy=StrategyKind.DIRECTIONAL_EDGE.value,
            status="OPEN",
            limit=100_000,
        )
        recent_directional_trades = self._paper_repository.trades(
            strategy=StrategyKind.DIRECTIONAL_EDGE.value,
            limit=100_000,
        )
        brake = _paper_directional_entry_brake(
            paper_summary,
            open_trades=open_directional_trades,
            recent_trades=recent_directional_trades,
            candidate=candidate,
            market=market,
            forecast=forecast,
        )
        if brake.active:
            payload = {
                "candidate_id": candidate.candidate_id,
                "label": _PAPER_LABEL,
                **brake.payload(),
            }
            abstains = self._record_abstain(
                state,
                cycle_id=cycle_id,
                strategy=StrategyKind.DIRECTIONAL_EDGE,
                reason=brake.reason,
                payload=payload,
            )
            return (
                False,
                {
                    "router_status": brake.reason,
                    "risk_approved": False,
                    "risk_reasons": list(brake.reasons),
                    **brake.payload(),
                },
                abstains,
            )
        # F06: Compute true risk budget, enforce venue min_order_size + size_step,
        # re-simulate depth at final share size, and recompute edge/expected_net_value cleanly.
        size_step = Decimal("0.01")
        min_order_shares = selected_book.minimum_order_size
        min_net_edge = (
            directional_policy.minimum_net_edge
            if directional_policy is not None
            else Decimal("0.03")
        )
        reduced_stake_payload = brake.payload()
        spendable_budget = max(
            Decimal("0"),
            Decimal(str(paper_summary.get("directional_spendable_capital", "0"))),
        )
        max_budget_usdc = min(
            spendable_budget,
            _KELLY_SIZING_POLICY.max_stake_usdc,
            brake.reduced_stake_cap if brake.stake_reduced else _KELLY_SIZING_POLICY.max_stake_usdc,
        )
        execution_quantity = pricing.filled_quantity
        kelly_payload: dict[str, object] = {}
        kelly_active = False
        current_equity = brake.paper_current_equity or Decimal(PAPER_INITIAL_EQUITY_USDC)
        if (
            assessment.selected_probability is not None
            and pricing.all_in_cost_per_share is not None
            and pricing.filled_quantity > Decimal("0")
        ):
            kelly_active = True
            kelly = size_binary_fractional_kelly(
                selected_probability=assessment.selected_probability,
                uncertainty_buffer=uncertainty_buffer,
                all_in_cost_per_share=pricing.all_in_cost_per_share,
                current_equity_usdc=current_equity,
                max_affordable_capital=max_budget_usdc,
                policy=_KELLY_SIZING_POLICY,
                minimum_order_shares=min_order_shares,
                size_step=size_step,
            )
            kelly_payload = kelly.as_dict()
            if not kelly.approved:
                abstains = self._record_abstain(
                    state,
                    cycle_id=cycle_id,
                    strategy=StrategyKind.DIRECTIONAL_EDGE,
                    reason=kelly.reason,
                    payload={
                        "candidate_id": candidate.candidate_id,
                        "label": _PAPER_LABEL,
                        "minimum_order_shares": str(min_order_shares),
                        "size_step": str(size_step),
                        **reduced_stake_payload,
                        **kelly_payload,
                    },
                )
                return (
                    False,
                    {
                        "router_status": kelly.reason,
                        "risk_approved": False,
                        "risk_reasons": [kelly.reason],
                        **reduced_stake_payload,
                        **kelly_payload,
                    },
                    abstains,
                )
            execution_quantity = kelly.target_shares
        else:
            if brake.stake_reduced and candidate.required_capital > brake.reduced_stake_cap:
                raw_shares = brake.reduced_stake_cap / pricing.all_in_cost_per_share
                steps = (raw_shares / size_step).to_integral_value(rounding=ROUND_DOWN)
                execution_quantity = steps * size_step

        if execution_quantity < min_order_shares:
            abstains = self._record_abstain(
                state,
                cycle_id=cycle_id,
                strategy=StrategyKind.DIRECTIONAL_EDGE,
                reason="ORDER_SIZE_BELOW_VENUE_MINIMUM",
                payload={
                    "candidate_id": candidate.candidate_id,
                    "execution_quantity": str(execution_quantity),
                    "minimum_order_shares": str(min_order_shares),
                    "label": _PAPER_LABEL,
                    **reduced_stake_payload,
                    **kelly_payload,
                },
            )
            return (
                False,
                {
                    "router_status": "ORDER_SIZE_BELOW_VENUE_MINIMUM",
                    "risk_approved": False,
                    "risk_reasons": ["ORDER_SIZE_BELOW_VENUE_MINIMUM"],
                    **reduced_stake_payload,
                    **kelly_payload,
                },
                abstains,
            )

        # F06: Re-simulate depth for the exact final share quantity whenever size changed.
        def _simulate_final(qty: Decimal) -> DepthSimulation:
            return simulate_depth(
                selected_book,
                selected_fee,
                side=OrderSide.BUY,
                requested_quantity=qty,
                limit_price=Decimal("1"),
                role=LiquidityRole.TAKER,
                observed_at=entry_checked_at,
                policy=entry_pricing_policy,
            )

        try:
            final_pricing = (
                pricing
                if execution_quantity == pricing.requested_quantity
                else _simulate_final(execution_quantity)
            )
        except PricingUnavailableError as exc:
            abstains = self._record_abstain(
                state,
                cycle_id=cycle_id,
                strategy=StrategyKind.DIRECTIONAL_EDGE,
                reason="STALE_BOOK_OR_FEE_AT_ENTRY",
                payload={
                    "candidate_id": candidate.candidate_id,
                    "error": _safe_error_text(exc),
                    "label": _PAPER_LABEL,
                },
            )
            return False, {"router_status": "STALE_BOOK_OR_FEE_AT_ENTRY"}, abstains

        if (
            final_pricing.fill_fraction != Decimal("1")
            or final_pricing.all_in_cost_per_share is None
            or final_pricing.vwap is None
            or final_pricing.worst_price is None
        ):
            abstains = self._record_abstain(
                state,
                cycle_id=cycle_id,
                strategy=StrategyKind.DIRECTIONAL_EDGE,
                reason="INSUFFICIENT_DEPTH_FOR_FINAL_SIZE",
                payload={
                    "candidate_id": candidate.candidate_id,
                    "requested_shares": str(execution_quantity),
                    "fill_fraction": str(final_pricing.fill_fraction),
                    "label": _PAPER_LABEL,
                    **reduced_stake_payload,
                    **kelly_payload,
                },
            )
            return (
                False,
                {
                    "router_status": "INSUFFICIENT_DEPTH_FOR_FINAL_SIZE",
                    "risk_approved": False,
                    "risk_reasons": ["INSUFFICIENT_DEPTH_FOR_FINAL_SIZE"],
                    **reduced_stake_payload,
                    **kelly_payload,
                },
                abstains,
            )

        # F06 / Round-3: Converge depth-walked re-pricing with fractional Kelly budget so
        # final_required_capital <= effective_budget_usdc (min(max_budget_usdc, kelly target))
        # and persisted kelly_payload reflects the actual executed all-in cost per share.
        final_required_capital = final_pricing.all_in_cost_per_share * execution_quantity
        effective_budget_usdc = max_budget_usdc
        budget_reprice_steps = 0
        max_reprice_steps = 6
        while True:
            kelly_target_shares: Decimal | None = None
            if kelly_active and assessment.selected_probability is not None:
                kelly_recheck = size_binary_fractional_kelly(
                    selected_probability=assessment.selected_probability,
                    uncertainty_buffer=uncertainty_buffer,
                    all_in_cost_per_share=final_pricing.all_in_cost_per_share,
                    current_equity_usdc=current_equity,
                    max_affordable_capital=max_budget_usdc,
                    policy=_KELLY_SIZING_POLICY,
                    minimum_order_shares=min_order_shares,
                    size_step=size_step,
                )
                kelly_payload = kelly_recheck.as_dict()
                if not kelly_recheck.approved:
                    abstains = self._record_abstain(
                        state,
                        cycle_id=cycle_id,
                        strategy=StrategyKind.DIRECTIONAL_EDGE,
                        reason=kelly_recheck.reason,
                        payload={
                            "candidate_id": candidate.candidate_id,
                            "final_shares": str(execution_quantity),
                            "final_all_in_cost": str(final_pricing.all_in_cost_per_share),
                            "max_budget_usdc": str(max_budget_usdc),
                            "budget_reprice_steps": budget_reprice_steps,
                            "label": _PAPER_LABEL,
                            **reduced_stake_payload,
                            **kelly_payload,
                        },
                    )
                    return (
                        False,
                        {
                            "router_status": kelly_recheck.reason,
                            "risk_approved": False,
                            "risk_reasons": [kelly_recheck.reason],
                            **reduced_stake_payload,
                            **kelly_payload,
                        },
                        abstains,
                    )
                effective_budget_usdc = min(max_budget_usdc, kelly_recheck.target_stake_usdc)
                kelly_target_shares = kelly_recheck.target_shares

            exceeds_budget = (
                effective_budget_usdc > Decimal("0")
                and final_required_capital > effective_budget_usdc
            )
            exceeds_kelly_shares = (
                kelly_target_shares is not None and execution_quantity > kelly_target_shares
            )
            if not (exceeds_budget or exceeds_kelly_shares):
                break
            if budget_reprice_steps >= max_reprice_steps:
                break
            budget_reprice_steps += 1
            shrunk_steps = (
                (effective_budget_usdc / final_pricing.all_in_cost_per_share) / size_step
            ).to_integral_value(rounding=ROUND_DOWN)
            shrunk_qty = shrunk_steps * size_step
            if kelly_target_shares is not None:
                shrunk_qty = min(shrunk_qty, kelly_target_shares)
            if shrunk_qty >= execution_quantity:
                shrunk_qty = execution_quantity - size_step
            if shrunk_qty < min_order_shares:
                abstains = self._record_abstain(
                    state,
                    cycle_id=cycle_id,
                    strategy=StrategyKind.DIRECTIONAL_EDGE,
                    reason="KELLY_STAKE_BELOW_MIN_ORDER_SIZE",
                    payload={
                        "candidate_id": candidate.candidate_id,
                        "shrunk_shares": str(shrunk_qty),
                        "minimum_order_shares": str(min_order_shares),
                        "max_budget_usdc": str(max_budget_usdc),
                        "effective_budget_usdc": str(effective_budget_usdc),
                        "budget_reprice_steps": budget_reprice_steps,
                        "label": _PAPER_LABEL,
                        **reduced_stake_payload,
                        **kelly_payload,
                    },
                )
                return (
                    False,
                    {
                        "router_status": "KELLY_STAKE_BELOW_MIN_ORDER_SIZE",
                        "risk_approved": False,
                        "risk_reasons": ["KELLY_STAKE_BELOW_MIN_ORDER_SIZE"],
                        **reduced_stake_payload,
                        **kelly_payload,
                    },
                    abstains,
                )
            execution_quantity = shrunk_qty
            final_pricing = _simulate_final(execution_quantity)
            if (
                final_pricing.fill_fraction != Decimal("1")
                or final_pricing.all_in_cost_per_share is None
                or final_pricing.vwap is None
                or final_pricing.worst_price is None
            ):
                abstains = self._record_abstain(
                    state,
                    cycle_id=cycle_id,
                    strategy=StrategyKind.DIRECTIONAL_EDGE,
                    reason="INSUFFICIENT_DEPTH_FOR_FINAL_SIZE",
                    payload={"candidate_id": candidate.candidate_id, "label": _PAPER_LABEL},
                )
                return False, {"router_status": "INSUFFICIENT_DEPTH_FOR_FINAL_SIZE"}, abstains
            final_required_capital = final_pricing.all_in_cost_per_share * execution_quantity

        if effective_budget_usdc > Decimal("0") and final_required_capital > effective_budget_usdc:
            abstains = self._record_abstain(
                state,
                cycle_id=cycle_id,
                strategy=StrategyKind.DIRECTIONAL_EDGE,
                reason="KELLY_BUDGET_EXCEEDED_AFTER_REPRICE",
                payload={
                    "candidate_id": candidate.candidate_id,
                    "final_shares": str(execution_quantity),
                    "final_required_capital_usdc": str(final_required_capital),
                    "max_budget_usdc": str(max_budget_usdc),
                    "effective_budget_usdc": str(effective_budget_usdc),
                    "budget_reprice_steps": budget_reprice_steps,
                    "label": _PAPER_LABEL,
                    **reduced_stake_payload,
                    **kelly_payload,
                },
            )
            return (
                False,
                {
                    "router_status": "KELLY_BUDGET_EXCEEDED_AFTER_REPRICE",
                    "risk_approved": False,
                    "risk_reasons": ["KELLY_BUDGET_EXCEEDED_AFTER_REPRICE"],
                    **reduced_stake_payload,
                    **kelly_payload,
                },
                abstains,
            )

        pricing = final_pricing
        assert pricing.all_in_cost_per_share is not None
        assert pricing.vwap is not None
        assert pricing.worst_price is not None
        execution_fee = pricing.total_fee_usdc
        final_net_edge = (
            assessment.selected_probability - pricing.all_in_cost_per_share - uncertainty_buffer
            if assessment.selected_probability is not None
            else (assessment.net_edge or Decimal("0"))
        )
        if final_net_edge < min_net_edge:
            abstains = self._record_abstain(
                state,
                cycle_id=cycle_id,
                strategy=StrategyKind.DIRECTIONAL_EDGE,
                reason="NET_EDGE_BELOW_MINIMUM_AFTER_RESIZE",
                payload={
                    "candidate_id": candidate.candidate_id,
                    "final_shares": str(execution_quantity),
                    "final_all_in_cost": str(pricing.all_in_cost_per_share),
                    "final_net_edge": str(final_net_edge),
                    "minimum_net_edge": str(min_net_edge),
                    "label": _PAPER_LABEL,
                    **reduced_stake_payload,
                    **kelly_payload,
                },
            )
            return (
                False,
                {
                    "router_status": "NET_EDGE_BELOW_MINIMUM_AFTER_RESIZE",
                    "risk_approved": False,
                    "risk_reasons": ["NET_EDGE_BELOW_MINIMUM_AFTER_RESIZE"],
                    **reduced_stake_payload,
                    **kelly_payload,
                },
                abstains,
            )
        # Recompute expected_net_value directly from final edge * final shares (no double division).
        candidate = replace(
            candidate,
            required_capital=final_required_capital,
            expected_net_value=final_net_edge * execution_quantity,
        )
        sizing_payload = {
            **reduced_stake_payload,
            **kelly_payload,
            "minimum_order_shares": str(min_order_shares),
            "size_step": str(size_step),
            "final_shares": str(execution_quantity),
            "final_all_in_cost": str(pricing.all_in_cost_per_share),
            "final_required_capital_usdc": str(final_required_capital),
            "max_budget_usdc": str(max_budget_usdc),
            "budget_reprice_steps": budget_reprice_steps,
            "final_net_edge": str(final_net_edge),
            "underdog_selected": (
                assessment.selected_probability is not None
                and assessment.selected_probability < Decimal("0.50")
            ),
        }
        capital = _paper_capital_gate(
            paper_summary,
            candidate.required_capital,
            raw_available_key="directional_raw_available_capital",
        )
        if capital.status != "PAPER_CAPITAL_OK":
            payload = {
                "candidate_id": candidate.candidate_id,
                "label": _PAPER_LABEL,
                "raw_available_capital": capital.raw_available_capital,
                "spendable_capital": capital.spendable_capital,
                "required_capital": str(candidate.required_capital),
                "open_cost_basis": paper_summary.get("open_cost_basis"),
                "directional_open_cost_basis": paper_summary.get(
                    "directional_open_cost_basis"
                ),
                "structural_open_cost_basis": paper_summary.get(
                    "structural_open_cost_basis"
                ),
                "expired_but_unsettled_cost_basis": paper_summary.get(
                    "expired_but_unsettled_cost_basis"
                ),
                "unfilled_reservations": paper_summary.get("unfilled_reservations"),
                "open_trade_count": paper_summary.get("open_trade_count"),
                "open_unique_condition_count": paper_summary.get(
                    "open_unique_condition_count"
                ),
                "legacy_missing_window_end_count": paper_summary.get(
                    "legacy_missing_window_end_count"
                ),
                **sizing_payload,
            }
            abstains = self._record_abstain(
                state,
                cycle_id=cycle_id,
                strategy=StrategyKind.DIRECTIONAL_EDGE,
                reason=capital.status,
                payload=payload,
            )
            return False, {"router_status": capital.status, **payload}, abstains
        routing = route_opportunities(
            (
                RoutingOpportunity(
                    candidate,
                    market.condition_id,
                    token_ids,
                    Decimal("1"),
                    Decimal("1"),
                ),
            ),
            snapshot=self._router_snapshot_from_paper(entry_checked_at),
            available_capital=capital.spendable_decimal,
            policy=RouterPolicy(
                "v3.15.4-directional-router",
                (
                    StrategyKind.DIRECTIONAL_EDGE,
                    StrategyKind.STRUCTURAL_ARBITRAGE,
                    StrategyKind.DUAL40,
                ),
                False,
            ),
            now=entry_checked_at,
        )
        if routing.selected is None:
            abstains = self._record_abstain(
                state,
                cycle_id=cycle_id,
                strategy=StrategyKind.DIRECTIONAL_EDGE,
                reason="ROUTER_REJECTED_DIRECTIONAL",
                payload={"candidate_id": candidate.candidate_id, "label": _PAPER_LABEL},
            )
            return False, {"router_status": "ROUTER_REJECTED_DIRECTIONAL"}, abstains
        # F07: Use UTC-day settled PnL for daily loss checks; keep cumulative equity/DD separate.
        portfolio_state = self._portfolio_state_from_paper(
            entry_checked_at,
            bankroll_key="directional_spendable_capital",
            realized_pnl_key="directional_realized_pnl_today",
        )
        risk = _risk_decision(
            candidate,
            market,
            state,
            portfolio_state=portfolio_state,
            approved_id=f"risk:{candidate.candidate_id}",
            pricing=pricing,
            required_shares=execution_quantity,
            assessed_at=entry_checked_at,
        )
        if not risk.approved:
            risk_diagnostics = _portfolio_risk_diagnostics(
                portfolio_state,
                risk.reason_codes,
                entry_checked_at,
            )
            abstains = self._record_abstain(
                state,
                cycle_id=cycle_id,
                strategy=StrategyKind.DIRECTIONAL_EDGE,
                reason=";".join(risk.reason_codes),
                payload={
                    "candidate_id": candidate.candidate_id,
                    "risk_decision_id": risk.risk_decision_id,
                    **risk_diagnostics,
                    **sizing_payload,
                    "label": _PAPER_LABEL,
                },
            )
            return (
                False,
                {
                    "router_status": "ROUTED",
                    "risk_decision_id": risk.risk_decision_id,
                    "risk_approved": False,
                    "risk_reasons": list(risk.reason_codes),
                    **risk_diagnostics,
                    **sizing_payload,
                },
                abstains,
            )
        submitted_at = self._clock.utc_now()
        if submitted_at > candidate.expires_at or submitted_at >= market.window_end:
            abstains = self._record_abstain(
                state,
                cycle_id=cycle_id,
                strategy=StrategyKind.DIRECTIONAL_EDGE,
                reason="CANDIDATE_EXPIRED_BEFORE_SUBMIT",
                payload={
                    "candidate_id": candidate.candidate_id,
                    "submitted_at": submitted_at.isoformat(),
                    "expires_at": candidate.expires_at.isoformat(),
                    "label": _PAPER_LABEL,
                },
            )
            return False, {"router_status": "CANDIDATE_EXPIRED_BEFORE_SUBMIT"}, abstains
        if (
            directional_policy is not None
            and directional_policy.target_checkpoint_seconds is not None
            and directional_policy.checkpoint_tolerance_seconds is not None
        ):
            submit_tte = Decimal(str((market.window_end - submitted_at).total_seconds()))
            if (
                abs(submit_tte - directional_policy.target_checkpoint_seconds)
                > directional_policy.checkpoint_tolerance_seconds
            ):
                abstains = self._record_abstain(
                    state,
                    cycle_id=cycle_id,
                    strategy=StrategyKind.DIRECTIONAL_EDGE,
                    reason="CHECKPOINT_WINDOW_MISMATCH_BEFORE_SUBMIT",
                    payload={
                        "candidate_id": candidate.candidate_id,
                        "submitted_at": submitted_at.isoformat(),
                        "submit_tte_seconds": str(submit_tte),
                        "target_checkpoint_seconds": str(
                            directional_policy.target_checkpoint_seconds
                        ),
                        "checkpoint_tolerance_seconds": str(
                            directional_policy.checkpoint_tolerance_seconds
                        ),
                        "label": _PAPER_LABEL,
                    },
                )
                return (
                    False,
                    {"router_status": "CHECKPOINT_WINDOW_MISMATCH_BEFORE_SUBMIT"},
                    abstains,
                )
        try:
            simulate_depth(
                selected_book,
                selected_fee,
                side=OrderSide.BUY,
                requested_quantity=execution_quantity,
                limit_price=Decimal("1"),
                role=LiquidityRole.TAKER,
                observed_at=submitted_at,
                policy=entry_pricing_policy,
            )
        except PricingUnavailableError as exc:
            abstains = self._record_abstain(
                state,
                cycle_id=cycle_id,
                strategy=StrategyKind.DIRECTIONAL_EDGE,
                reason="STALE_BOOK_OR_FEE_BEFORE_SUBMIT",
                payload={
                    "candidate_id": candidate.candidate_id,
                    "submitted_at": submitted_at.isoformat(),
                    "error": _safe_error_text(exc),
                    "label": _PAPER_LABEL,
                },
            )
            return False, {"router_status": "STALE_BOOK_OR_FEE_BEFORE_SUBMIT"}, abstains
        plan = build_directional_paper_plan(
            candidate,
            market,
            risk,
            decision_id=f"decision:{candidate.candidate_id}",
            quantity=execution_quantity,
            limit_price=pricing.worst_price,
            created_at=submitted_at,
        )
        filled_at = self._clock.utc_now()
        gateway = PaperGateway(self._paper_repository)
        result, trade = gateway.execute_with_trade_snapshot(
            plan,
            (
                PaperFillEvidence(
                    plan.intents[0].client_order_id,
                    execution_quantity,
                    pricing.vwap,
                    execution_fee,
                    selected_book.lineage.source_ts or state.observed_at,
                    filled_at,
                ),
            ),
            now=filled_at,
            kill_switch_active=False,
            ledger_reconciled=True,
            strategy=StrategyKind.DIRECTIONAL_EDGE.value,
            asset=market.asset.value,
            horizon=market.horizon.value,
            condition_id=market.condition_id,
            side=selected_side.value,
            trade_payload={
                "asset": market.asset.value,
                "horizon": market.horizon.value,
                "condition_id": market.condition_id,
                "market_id": market.market_id,
                "window_start": market.window_start.isoformat(),
                "window_end": market.window_end.isoformat(),
                "side": selected_side.value,
                "observed_at": state.observed_at.isoformat(),
                "decision_at": entry_checked_at.isoformat(),
                "submitted_at": submitted_at.isoformat(),
                "filled_at": filled_at.isoformat(),
                "ptb": str(state.price_to_beat.value)
                if state.price_to_beat is not None
                else None,
                "p_up": str(forecast.p_up) if forecast is not None else None,
                "p_down": str(forecast.p_down) if forecast is not None else None,
                "executable_cost": str(pricing.all_in_cost_per_share),
                "entry_vwap": str(pricing.vwap),
                "fee": str(execution_fee),
                "fee_formula_version": pricing.fee_formula_version,
                "fee_schedule_version": pricing.fee_schedule_version,
                "fee_rate": str(pricing.fee_rate) if pricing.fee_rate is not None else None,
                "fee_exponent": (
                    str(pricing.fee_exponent) if pricing.fee_exponent is not None else None
                ),
                "net_edge": str(final_net_edge),
                "expected_net_value": str(candidate.expected_net_value),
                "stake": str(candidate.required_capital),
                "cost_basis_usdc": str(candidate.required_capital),
                "shares": str(execution_quantity),
                "model_version": forecast.model_version if forecast is not None else None,
                "model_artifact_checksum": (
                    v2_artifact.artifact_checksum
                    if v2_artifact is not None
                    else governance.artifact_checksum
                    if governance is not None
                    else None
                ),
                "promotion_id": governance.promotion_id if governance is not None else None,
                "promoted_at": (
                    governance.promoted_at.isoformat()
                    if governance is not None and governance.promoted_at is not None
                    else None
                ),
                "model_frozen_at": (
                    v2_artifact.trained_through.isoformat() if v2_artifact is not None else None
                ),
                "selected_checkpoint": (
                    v2_artifact.selected_checkpoint if v2_artifact is not None else None
                ),
                "checkpoint_tolerance_seconds": (
                    v2_artifact.checkpoint_tolerance_seconds if v2_artifact is not None else None
                ),
                "decision_policy": (
                    {
                        "min_net_edge": str(directional_policy.minimum_net_edge),
                        "uncertainty_buffer": str(directional_policy.uncertainty_buffer),
                        "target_checkpoint_seconds": (
                            str(directional_policy.target_checkpoint_seconds)
                            if directional_policy.target_checkpoint_seconds is not None
                            else None
                        ),
                        "checkpoint_tolerance_seconds": (
                            str(directional_policy.checkpoint_tolerance_seconds)
                            if directional_policy.checkpoint_tolerance_seconds is not None
                            else None
                        ),
                    }
                    if directional_policy is not None
                    else None
                ),
                "calibration_version": calibration_version,
                "risk_decision_id": risk.risk_decision_id,
                "risk_approved": True,
                **sizing_payload,
                "position_status": "OPEN",
                "real_order_submission": False,
                "label": _PAPER_LABEL,
            },
            observed_at=state.observed_at,
            decision_at=entry_checked_at,
            submitted_at=submitted_at,
            filled_at=filled_at,
        )
        return (
            True,
            {
                "router_status": "ROUTED",
                "risk_decision_id": risk.risk_decision_id,
                "risk_approved": True,
                "paper_trade_id": trade.trade_id,
                "paper_fill_status": "FILLED" if result.fills else "ACKNOWLEDGED",
                **sizing_payload,
            },
            0,
        )

    def _active_directional_conditions(self, now: datetime) -> set[str]:
        active = set()
        for trade in self._paper_repository.trades(
            strategy=StrategyKind.DIRECTIONAL_EDGE.value,
            status="OPEN",
            limit=100_000,
        ):
            active.add(trade.condition_id)
        return active

    def _router_snapshot_from_paper(self, now: datetime) -> RouterSnapshot:
        claims: list[RouterClaim] = []
        for trade in self._paper_repository.trades(
            strategy=StrategyKind.DIRECTIONAL_EDGE.value,
            status="OPEN",
            limit=100_000,
        ):
            window_end = _payload_datetime(trade.payload.get("window_end")) or (
                now + timedelta(minutes=5)
            )
            if window_end <= now:
                continue
            if str(trade.payload.get("fill_status", "")).upper() == "FILLED":
                continue
            stake = _payload_decimal(trade.payload, "cost_basis_usdc", "stake")
            if stake <= Decimal("0"):
                continue
            claims.append(
                RouterClaim(
                    claim_id=f"paper-open:{trade.trade_id}",
                    idempotency_key=f"paper-open:{trade.trade_id}",
                    candidate_id=trade.decision_id,
                    condition_id=trade.condition_id,
                    token_ids=(str(trade.payload.get("token_id", trade.trade_id)),),
                    strategy=StrategyKind.DIRECTIONAL_EDGE,
                    reserved_capital=stake,
                    created_at=trade.observed_at,
                    expires_at=window_end,
                    status=ClaimStatus.ACTIVE,
                )
            )
        return RouterSnapshot(0, tuple(claims), ())

    def _portfolio_state_from_paper(
        self,
        now: datetime,
        *,
        bankroll_key: str = "spendable_capital",
        realized_pnl_key: str = "realized_pnl_today",
    ) -> PortfolioState:
        summary = self._paper_repository.summary(now=now)
        consecutive_losses = int(str(summary["current_losing_streak"]))
        cooldown_until = _paper_cooldown_until(summary, consecutive_losses)
        exposures = []
        for trade in self._paper_repository.trades(
            strategy=StrategyKind.DIRECTIONAL_EDGE.value,
            status="OPEN",
            limit=100_000,
        ):
            window_end = _payload_datetime(trade.payload.get("window_end")) or (
                now + timedelta(minutes=5)
            )
            stake = _payload_decimal(trade.payload, "cost_basis_usdc", "stake")
            if stake <= Decimal("0"):
                continue
            exposure_window_end = window_end
            if exposure_window_end <= now:
                exposure_window_end = now + timedelta(seconds=1)
            exposures.append(
                OpenExposure(
                    trade.trade_id,
                    trade.condition_id,
                    Asset(trade.asset),
                    Horizon(trade.horizon),
                    stake,
                    exposure_window_end,
                )
            )
        return PortfolioState(
            Decimal(str(summary[bankroll_key])),
            tuple(exposures),
            Decimal(str(summary[realized_pnl_key])),
            Decimal(str(summary["maximum_drawdown"])),
            consecutive_losses,
            cooldown_until,
            False,
            True,
            now,
        )

    def _directional_pricing(
        self, state: ShadowMarketState
    ) -> tuple[DepthSimulation | None, DepthSimulation | None, str]:
        if state.discovery is None or state.up_book is None or state.down_book is None:
            return None, None, "EXECUTABLE_PRICE_UNAVAILABLE"
        up_fee = state.up_fee_schedule or state.fee_schedule
        down_fee = state.down_fee_schedule or state.fee_schedule
        if up_fee is None or down_fee is None:
            return None, None, "FEE_SCHEDULE_UNAVAILABLE"
        try:
            requested_quantity = max(
                state.up_book.minimum_order_size,
                state.down_book.minimum_order_size,
                Decimal("1"),
            )
            policy = PricingPolicy(
                max_book_age=timedelta(seconds=30),
                max_fee_age=timedelta(seconds=30),
                slippage_buffer_bps=Decimal("10"),
                fee_buffer_bps=Decimal("500"),
            )
            up = simulate_depth(
                state.up_book,
                up_fee,
                side=OrderSide.BUY,
                requested_quantity=requested_quantity,
                limit_price=Decimal("1"),
                role=LiquidityRole.TAKER,
                observed_at=state.observed_at,
                policy=policy,
            )
            down = simulate_depth(
                state.down_book,
                down_fee,
                side=OrderSide.BUY,
                requested_quantity=requested_quantity,
                limit_price=Decimal("1"),
                role=LiquidityRole.TAKER,
                observed_at=state.observed_at,
                policy=policy,
            )
            return up, down, "EXECUTABLE_PRICE_READY"
        except Exception as exc:
            return None, None, f"EXECUTABLE_PRICE_UNAVAILABLE:{_safe_error_text(exc)}"

    def _shadow_model_status(self, state: ShadowMarketState) -> ShadowBucketModelStatus:
        readiness = self._registry.state_for(state.bucket).readiness
        corpus_count = 0
        if self._directional_corpus_repository is not None:
            corpus_count = self._directional_corpus_repository.count(
                asset=state.bucket.asset, horizon=state.bucket.horizon
            )
        if readiness.ready:
            return ShadowBucketModelStatus(
                state.bucket.asset,
                state.bucket.horizon,
                ShadowModelState.SHADOW_CANDIDATE,
                readiness,
                "SHADOW_MODEL_READY",
                calibration_version=readiness.calibration_version,
                corpus_sample_count=corpus_count,
            )
        return ShadowBucketModelStatus(
            state.bucket.asset,
            state.bucket.horizon,
            ShadowModelState.TRAINING_CORPUS_REQUIRED
            if corpus_count == 0
            else ShadowModelState.INSUFFICIENT_SAMPLE,
            readiness,
            "TRAINING_CORPUS_REQUIRED" if corpus_count == 0 else "INSUFFICIENT_TRAINING_SAMPLE",
            corpus_sample_count=corpus_count,
        )

    def _save_directional_corpus_placeholder(
        self,
        state: ShadowMarketState,
        *,
        cycle_id: str,
        reason: str,
        model_status: ShadowBucketModelStatus,
        up_pricing: DepthSimulation | None = None,
        down_pricing: DepthSimulation | None = None,
        pricing_status: str | None = None,
    ) -> None:
        if self._directional_corpus_repository is None or state.discovery is None:
            return
        market = state.discovery.market
        valuation_pricing = _checkpoint_valuation_pricing(
            state,
            up_pricing=up_pricing,
            down_pricing=down_pricing,
            pricing_status=pricing_status,
        )
        self._directional_corpus_repository.save_pre_outcome(
            record_id=(
                f"{cycle_id}:directional-corpus:{state.bucket.asset.value}:"
                f"{state.bucket.horizon.value}:{market.condition_id}"
            ),
            asset=state.bucket.asset,
            horizon=state.bucket.horizon,
            condition_id=market.condition_id,
            observed_at=state.observed_at,
            payload={
                "market_id": market.market_id,
                "window_start": market.window_start,
                "window_end": market.window_end,
                "official_reference_ready": state.official_reference is not None,
                "proxy_reference_ready": state.proxy_reference is not None,
                "book_ready": state.up_book is not None and state.down_book is not None,
                "feature_vector": _feature_vector_payload(state.directional_features),
                "price_to_beat": _price_to_beat_payload(state.price_to_beat),
                "valuation_pricing": valuation_pricing,
                "directional_reason": reason,
                "model_state": model_status.state.value,
                "label": _PAPER_LABEL,
            },
        )
        self._save_directional_checkpoint_observation(
            state,
            cycle_id=cycle_id,
            valuation_pricing=valuation_pricing,
        )

    def _save_directional_checkpoint_observation(
        self,
        state: ShadowMarketState,
        *,
        cycle_id: str,
        valuation_pricing: Mapping[str, object] | None = None,
    ) -> None:
        if (
            self._directional_corpus_repository is None
            or state.discovery is None
            or state.directional_features is None
        ):
            return
        market = state.discovery.market
        tte = market.window_end - state.observed_at
        actual_tte_seconds = round(tte.total_seconds())
        target = next(
            (
                item
                for item in _DIRECTIONAL_CHECKPOINT_TARGETS_SECONDS
                if abs(actual_tte_seconds - item)
                <= _DIRECTIONAL_CHECKPOINT_TOLERANCE_SECONDS
            ),
            None,
        )
        if target is None:
            return
        feature_schema_version = state.directional_features.feature_set_version
        effective_valuation = (
            dict(valuation_pricing)
            if valuation_pricing is not None
            else _checkpoint_valuation_pricing(
                state, up_pricing=None, down_pricing=None, pricing_status=None
            )
        )
        self._directional_corpus_repository.save_checkpoint_observation(
            checkpoint_id=(
                f"{cycle_id}:directional-checkpoint:{state.bucket.asset.value}:"
                f"{state.bucket.horizon.value}:{target}:{market.condition_id}:"
                f"{feature_schema_version}"
            ),
            asset=state.bucket.asset,
            horizon=state.bucket.horizon,
            condition_id=market.condition_id,
            checkpoint_target_tte_seconds=target,
            feature_schema_version=feature_schema_version,
            observed_at=state.observed_at,
            actual_tte_seconds=actual_tte_seconds,
            payload={
                "market_id": market.market_id,
                "window_start": market.window_start,
                "window_end": market.window_end,
                "checkpoint_target_tte_seconds": target,
                "checkpoint_tolerance_seconds": _DIRECTIONAL_CHECKPOINT_TOLERANCE_SECONDS,
                "actual_tte_seconds": actual_tte_seconds,
                "feature_vector": _feature_vector_payload(state.directional_features),
                "price_to_beat": _price_to_beat_payload(state.price_to_beat),
                "valuation_pricing": effective_valuation,
                "official_reference_ready": state.official_reference is not None,
                "proxy_reference_ready": state.proxy_reference is not None,
                "book_ready": state.up_book is not None and state.down_book is not None,
                "label": _PAPER_LABEL,
            },
        )

    def _save_sol5m_prospective_evidence(
        self,
        state: ShadowMarketState,
        *,
        cycle_id: str,
        up_pricing: DepthSimulation | None,
        down_pricing: DepthSimulation | None,
        directional_pricing_status: str,
    ) -> None:
        if (
            self._directional_corpus_repository is None
            or state.discovery is None
            or state.directional_features is None
            or state.bucket.asset is not Asset.SOL
            or state.bucket.horizon is not Horizon.FIVE_MINUTES
        ):
            return
        market = state.discovery.market
        if state.observed_at <= P2_3_SOL5M_PROSPECTIVE_CUTOFF:
            return
        tte = market.window_end - state.observed_at
        actual_tte_seconds = round(tte.total_seconds())
        if (
            abs(actual_tte_seconds - P2_3_SOL5M_PROSPECTIVE_TARGET_CHECKPOINT)
            > _DIRECTIONAL_CHECKPOINT_TOLERANCE_SECONDS
        ):
            return
        challenger = self._sol5m_challenger()
        valid_capture_start = _payload_datetime(challenger.spec.get("valid_capture_start"))
        if valid_capture_start is not None and state.observed_at <= valid_capture_start:
            return
        feature_row = _p2_3_sol5m_feature_row(state.directional_features)
        prediction = (
            challenger.predict(feature_row)
            if feature_row is not None
            else {
                "status": "FEATURE_VECTOR_UNAVAILABLE",
                "reason": "FEATURE_VECTOR_MISSING_OR_NON_FINITE",
                "model_id": challenger.model_id,
            }
        )
        prediction_status = "VALID" if prediction.get("status") == "READY" else str(
            prediction.get("status", "UNKNOWN")
        )
        prediction_failure_reason = (
            None if prediction_status == "VALID" else str(prediction.get("reason", "UNKNOWN"))
        )
        predicted_side = (
            str(prediction["predicted_side"])
            if prediction.get("status") == "READY" and prediction.get("predicted_side")
            else None
        )
        up_cost = _pricing_cost_float(up_pricing)
        down_cost = _pricing_cost_float(down_pricing)
        if predicted_side == "UP":
            selected_cost = up_cost
        elif predicted_side == "DOWN":
            selected_cost = down_cost
        else:
            selected_cost = None
        prospective_pricing_status, pricing_failure_reason = _prospective_pricing_status(
            directional_pricing_status=directional_pricing_status,
            up_cost=up_cost,
            down_cost=down_cost,
        )
        pricing_diagnostics = _prospective_pricing_diagnostics(
            observed_at=state.observed_at,
            up_book=state.up_book,
            down_book=state.down_book,
            up_fee=state.up_fee_schedule or state.fee_schedule,
            down_fee=state.down_fee_schedule or state.fee_schedule,
            up_pricing=up_pricing,
            down_pricing=down_pricing,
            directional_pricing_status=directional_pricing_status,
        )
        timing_status = (
            "CHECKPOINT_45S_WITHIN_TOLERANCE"
            if abs(actual_tte_seconds - P2_3_SOL5M_PROSPECTIVE_TARGET_CHECKPOINT)
            <= _DIRECTIONAL_CHECKPOINT_TOLERANCE_SECONDS
            else "CHECKPOINT_OUTSIDE_TOLERANCE"
        )
        economic_eligible = (
            prediction_status == "VALID"
            and prospective_pricing_status == "CHECKPOINT_EXECUTABLE_PRICING_READY"
            and timing_status == "CHECKPOINT_45S_WITHIN_TOLERANCE"
            and selected_cost is not None
        )
        self._directional_corpus_repository.save_sol5m_prospective_evidence(
            evidence_id=(
                f"{cycle_id}:sol5m-prospective:"
                f"{P2_3_SOL5M_PROSPECTIVE_TARGET_CHECKPOINT}:{market.condition_id}:"
                f"{challenger.model_id}:{SOL5M_PROSPECTIVE_EVIDENCE_SCHEMA_VERSION}"
            ),
            condition_id=market.condition_id,
            market_id=market.market_id,
            checkpoint_target_tte_seconds=P2_3_SOL5M_PROSPECTIVE_TARGET_CHECKPOINT,
            evidence_schema_version=SOL5M_PROSPECTIVE_EVIDENCE_SCHEMA_VERSION,
            feature_schema_version=state.directional_features.feature_set_version,
            model_id=challenger.model_id,
            model_artifact_checksum=challenger.artifact_checksum,
            observed_at=state.observed_at,
            actual_tte_seconds=actual_tte_seconds,
            predicted_side=predicted_side,
            raw_model_probability=_optional_float(prediction.get("raw_model_probability")),
            calibrated_probability=_optional_float(prediction.get("calibrated_probability")),
            selected_probability=_optional_float(prediction.get("selected_probability")),
            selected_side_executable_cost=selected_cost,
            up_executable_cost=up_cost,
            down_executable_cost=down_cost,
            pricing_status=prospective_pricing_status,
            prediction_status=prediction_status,
            prediction_failure_reason=prediction_failure_reason,
            pricing_failure_reason=pricing_failure_reason,
            label_status="UNLABELED",
            economic_eligible=economic_eligible,
            valid_capture_start=valid_capture_start or state.observed_at,
            timing_status=timing_status,
            payload={
                "schema_version": SOL5M_PROSPECTIVE_EVIDENCE_SCHEMA_VERSION,
                "market_id": market.market_id,
                "window_start": market.window_start,
                "window_end": market.window_end,
                "checkpoint_target_tte_seconds": P2_3_SOL5M_PROSPECTIVE_TARGET_CHECKPOINT,
                "checkpoint_tolerance_seconds": _DIRECTIONAL_CHECKPOINT_TOLERANCE_SECONDS,
                "actual_tte_seconds": actual_tte_seconds,
                "feature_vector": _feature_vector_payload(state.directional_features),
                "price_to_beat": _price_to_beat_payload(state.price_to_beat),
                "model_id": challenger.model_id,
                "artifact_checksum": challenger.artifact_checksum,
                "artifact_status": challenger.status,
                "artifact_reason": challenger.reason,
                "artifact_spec": challenger.spec,
                "prediction": prediction,
                "prediction_status": prediction_status,
                "prediction_failure_reason": prediction_failure_reason,
                "up_executable_cost": up_cost,
                "down_executable_cost": down_cost,
                "selected_side_executable_cost": selected_cost,
                "pricing_status": prospective_pricing_status,
                "pricing_failure_reason": pricing_failure_reason,
                "pricing_diagnostics": pricing_diagnostics,
                "timing_status": timing_status,
                "economic_eligible": economic_eligible,
                "valid_capture_start": (
                    valid_capture_start.isoformat()
                    if valid_capture_start is not None
                    else state.observed_at.isoformat()
                ),
                "research_notional_usdc": str(P2_3_SOL5M_RESEARCH_NOTIONAL_USDC),
                "counterfactual_execution": False,
                "paper_execution_enabled": False,
                "real_order_submission": False,
                "label": _PAPER_LABEL,
            },
        )

    def _sol5m_challenger(self) -> P23FrozenChallenger:
        if (
            self._sol5m_frozen_challenger is None
            or not self._sol5m_frozen_challenger.ready
        ):
            self._sol5m_frozen_challenger = load_sol5m_research_artifact(
                P2_3R_SOL5M_DEFAULT_ARTIFACT_PATH
            )
            _shadow_runtime_log(
                "SOL5M_PROSPECTIVE_CHALLENGER_LOAD",
                window_id=self._evidence_window.window_id,
                status=self._sol5m_frozen_challenger.status,
                reason=self._sol5m_frozen_challenger.reason,
                model_id=self._sol5m_frozen_challenger.model_id,
                artifact_checksum=self._sol5m_frozen_challenger.artifact_checksum,
                artifact_path=str(P2_3R_SOL5M_DEFAULT_ARTIFACT_PATH),
                execution_permission="NONE",
                real_order_submission=False,
            )
        return self._sol5m_frozen_challenger

    def _evaluate_structural(self, state: ShadowMarketState, *, cycle_id: str) -> bool:
        if (
            state.discovery is None
            or state.up_book is None
            or state.down_book is None
            or (state.fee_schedule is None and state.up_fee_schedule is None)
            or (state.fee_schedule is None and state.down_fee_schedule is None)
        ):
            self._record_abstain(
                state,
                cycle_id=cycle_id,
                strategy=StrategyKind.STRUCTURAL_ARBITRAGE,
                reason="STRUCTURAL_INPUTS_UNAVAILABLE",
                payload={"label": _PAPER_LABEL},
            )
            return False
        policy = StructuralPolicy(
            target_shares=max(state.up_book.minimum_order_size, state.down_book.minimum_order_size),
            minimum_net_profit=Decimal("0.01"),
            cycle_buffer_bps=Decimal("10"),
            max_pair_skew=timedelta(seconds=5),
            pricing=PricingPolicy(
                max_book_age=timedelta(seconds=30),
                max_fee_age=timedelta(seconds=30),
                slippage_buffer_bps=Decimal("10"),
                fee_buffer_bps=Decimal("500"),
            ),
        )
        up_fee = state.up_fee_schedule or state.fee_schedule
        down_fee = state.down_fee_schedule or state.fee_schedule
        if up_fee is None or down_fee is None:
            raise RuntimeError("structural fee schedules disappeared after validation")
        try:
            thick_scan = scan_5_share_complete_set(
                state.discovery.market,
                state.up_book,
                state.down_book,
                up_fee,
                down_fee,
                observed_at=state.observed_at,
                policy=CompleteSetScannerPolicy(
                    target_shares=Decimal("5"),
                    candidate_cost_max=Decimal("0.85"),
                    watchlist_cost_max=Decimal("0.90"),
                    cycle_buffer_bps=Decimal("10"),
                    max_pair_skew=timedelta(seconds=5),
                    pricing=policy.pricing,
                ),
                paper_canary_enabled=STRUCTURAL_PAPER_CANARY_ENABLED,
            )
            self._append_shadow_event(
                event_id=(
                    f"{cycle_id}:{state.discovery.market.condition_id}:"
                    "structural-complete-set-5"
                ),
                window_id=self._evidence_window.window_id,
                event_type="STRUCTURAL_COMPLETE_SET_SCAN",
                bucket_key=f"{state.bucket.asset.value}-{state.bucket.horizon.value}",
                payload={
                    "strategy": StrategyKind.STRUCTURAL_ARBITRAGE.value,
                    "scanner_version": "P3_0_5_SHARE_COMPLETE_SET_V1",
                    "label": _PAPER_LABEL,
                    "paper_canary_enabled": STRUCTURAL_PAPER_CANARY_ENABLED,
                    "real_order_submission": False,
                    **thick_scan.as_dict(),
                },
                observed_at=state.observed_at,
            )
            maker_shadow = simulate_maker_shadow(
                state.discovery.market,
                state.up_book,
                state.down_book,
                up_fee,
                down_fee,
                observed_at=state.observed_at,
                policy=MakerShadowPolicy(
                    target_shares=Decimal("5"),
                    candidate_edge_min=Decimal("0.05"),
                    watchlist_edge_min=Decimal("0.01"),
                    max_ahead_depth=Decimal("50"),
                    max_one_leg_loss=Decimal("0.25"),
                    unwind_horizon=timedelta(seconds=5),
                    pricing=policy.pricing,
                ),
                paper_canary_enabled=STRUCTURAL_MAKER_PAPER_CANARY_ENABLED,
            )
            self._append_shadow_event(
                event_id=(
                    f"{cycle_id}:{state.discovery.market.condition_id}:"
                    "structural-maker-shadow"
                ),
                window_id=self._evidence_window.window_id,
                event_type="STRUCTURAL_MAKER_SHADOW_SIM",
                bucket_key=f"{state.bucket.asset.value}-{state.bucket.horizon.value}",
                payload={
                    "strategy": StrategyKind.STRUCTURAL_ARBITRAGE.value,
                    "scanner_version": "P4_0_MAKER_SHADOW_SIM_V1",
                    "label": _PAPER_LABEL,
                    "paper_canary_enabled": STRUCTURAL_MAKER_PAPER_CANARY_ENABLED,
                    "real_order_submission": False,
                    **maker_shadow.as_dict(),
                },
                observed_at=state.observed_at,
            )
        except Exception as exc:
            reason = _structural_market_quality_reason(exc)
            if reason is None:
                raise
            self._append_shadow_event(
                event_id=(
                    f"{cycle_id}:{state.discovery.market.condition_id}:"
                    f"structural-complete-set-5:{reason}"
                ),
                window_id=self._evidence_window.window_id,
                event_type="STRUCTURAL_COMPLETE_SET_SCAN",
                bucket_key=f"{state.bucket.asset.value}-{state.bucket.horizon.value}",
                payload={
                    "strategy": StrategyKind.STRUCTURAL_ARBITRAGE.value,
                    "scanner_version": "P3_0_5_SHARE_COMPLETE_SET_V1",
                    "label": _PAPER_LABEL,
                    "status": "ABSTAIN",
                    "reason": reason,
                    "stage": "STRUCTURAL_COMPLETE_SET_SCANNER",
                    "paper_canary_enabled": STRUCTURAL_PAPER_CANARY_ENABLED,
                    "real_order_submission": False,
                    "error_type": type(exc).__name__,
                },
                observed_at=state.observed_at,
            )
            self._append_shadow_event(
                event_id=(
                    f"{cycle_id}:{state.discovery.market.condition_id}:"
                    f"structural-maker-shadow:{reason}"
                ),
                window_id=self._evidence_window.window_id,
                event_type="STRUCTURAL_MAKER_SHADOW_SIM",
                bucket_key=f"{state.bucket.asset.value}-{state.bucket.horizon.value}",
                payload={
                    "strategy": StrategyKind.STRUCTURAL_ARBITRAGE.value,
                    "scanner_version": "P4_0_MAKER_SHADOW_SIM_V1",
                    "label": _PAPER_LABEL,
                    "status": "ABSTAIN",
                    "reason": reason,
                    "stage": "STRUCTURAL_MAKER_SHADOW_SIM",
                    "paper_canary_enabled": STRUCTURAL_MAKER_PAPER_CANARY_ENABLED,
                    "real_order_submission": False,
                    "error_type": type(exc).__name__,
                },
                observed_at=state.observed_at,
            )
            thick_scan = None
        scans_list = []
        for action in (StructuralAction.BUY_MERGE, StructuralAction.SPLIT_SELL):
            try:
                scans_list.append(
                    scan_complete_set(
                        state.discovery.market,
                        state.up_book,
                        state.down_book,
                        up_fee,
                        down_fee,
                        action=action,
                        observed_at=state.observed_at,
                        policy=policy,
                    )
                )
            except Exception as exc:
                reason = _structural_market_quality_reason(exc)
                if reason is None:
                    raise
                self._record_abstain(
                    state,
                    cycle_id=cycle_id,
                    strategy=StrategyKind.STRUCTURAL_ARBITRAGE,
                    reason=reason,
                    payload={
                        "label": _PAPER_LABEL,
                        "stage": "STRUCTURAL_RUNTIME",
                        "error_type": type(exc).__name__,
                    },
                )
                self._append_shadow_event(
                    event_id=(
                        f"{cycle_id}:{state.discovery.market.condition_id}:"
                        f"structural:{action.value}:{reason}"
                    ),
                    window_id=self._evidence_window.window_id,
                    event_type="STRUCTURAL_EVALUATION",
                    bucket_key=f"{state.bucket.asset.value}-{state.bucket.horizon.value}",
                    payload={
                        "strategy": StrategyKind.STRUCTURAL_ARBITRAGE.value,
                        "action": action.value,
                        "reason": reason,
                        "stage": "STRUCTURAL_RUNTIME",
                        "label": _PAPER_LABEL,
                    },
                    observed_at=state.observed_at,
                )
                return False
        scans = tuple(scans_list)
        executable = next((scan for scan in scans if scan.opportunity is not None), None)
        self._append_shadow_event(
            event_id=f"{cycle_id}:{state.discovery.market.condition_id}:structural",
            window_id=self._evidence_window.window_id,
            event_type="STRUCTURAL_EVALUATION",
            bucket_key=f"{state.bucket.asset.value}-{state.bucket.horizon.value}",
            payload={scan.action.value: scan.reason for scan in scans},
            observed_at=state.observed_at,
        )
        if executable is None or executable.opportunity is None:
            self._record_abstain(
                state,
                cycle_id=cycle_id,
                strategy=StrategyKind.STRUCTURAL_ARBITRAGE,
                reason=";".join(scan.reason for scan in scans),
                payload={"label": _PAPER_LABEL},
            )
            return False
        if executable.opportunity.action is not StructuralAction.BUY_MERGE:
            self._record_abstain(
                state,
                cycle_id=cycle_id,
                strategy=StrategyKind.STRUCTURAL_ARBITRAGE,
                reason="SPLIT_SELL_RESEARCH_ONLY",
                payload={"label": _PAPER_LABEL},
            )
            return False
        if not STRUCTURAL_PAPER_CANARY_ENABLED:
            self._record_abstain(
                state,
                cycle_id=cycle_id,
                strategy=StrategyKind.STRUCTURAL_ARBITRAGE,
                reason="STRUCTURAL_PAPER_CANARY_DISABLED",
                payload={
                    "label": _PAPER_LABEL,
                    "candidate_status": (
                        thick_scan.status.value if thick_scan is not None else "ABSTAIN"
                    ),
                    "candidate_reason": (
                        thick_scan.reason.value
                        if thick_scan is not None
                        else "SCANNER_DIAGNOSTIC_UNAVAILABLE"
                    ),
                    "complete_set_cost_5": (
                        None
                        if thick_scan is None or thick_scan.complete_set_cost is None
                        else str(thick_scan.complete_set_cost)
                    ),
                    "paper_canary_enabled": False,
                    "real_order_submission": False,
                },
            )
            return False
        self._execute_structural_paper(state, cycle_id=cycle_id, opportunity=executable.opportunity)
        return True

    def _execute_structural_paper(
        self,
        state: ShadowMarketState,
        *,
        cycle_id: str,
        opportunity: StructuralOpportunity,
    ) -> None:
        assert state.discovery is not None
        market = state.discovery.market
        token_ids = tuple(token.token_id for token in market.tokens)
        if (
            not market.condition_id
            or not market.market_id
            or len(token_ids) < 2
            or market.window_end <= market.window_start
        ):
            self._record_abstain(
                state,
                cycle_id=cycle_id,
                strategy=StrategyKind.STRUCTURAL_ARBITRAGE,
                reason="STRUCTURAL_WINDOW_METADATA_MISSING",
                payload={
                    "condition_id": market.condition_id,
                    "market_id": market.market_id,
                    "token_count": len(token_ids),
                    "window_start": market.window_start.isoformat(),
                    "window_end": market.window_end.isoformat(),
                    "label": _PAPER_LABEL,
                },
            )
            return
        entry_checked_at = self._clock.utc_now()
        market_lifecycle_reason = _market_lifecycle_reason(market, entry_checked_at)
        if market_lifecycle_reason is not None:
            self._record_abstain(
                state,
                cycle_id=cycle_id,
                strategy=StrategyKind.STRUCTURAL_ARBITRAGE,
                reason=market_lifecycle_reason,
                payload={
                    "condition_id": market.condition_id,
                    "entry_checked_at": entry_checked_at.isoformat(),
                    "label": _PAPER_LABEL,
                },
            )
            return
        candidate = StrategyCandidate(
            opportunity.opportunity_id,
            StrategyKind.STRUCTURAL_ARBITRAGE,
            market.market_id,
            opportunity.shares * opportunity.combined_price_per_share,
            opportunity.expected_net_profit,
            Decimal("1"),
            state.observed_at,
            min(market.window_end, state.observed_at + timedelta(seconds=5)),
        )
        # F05: Reject expired structural candidates and stale books/fees at real entry clock.
        if entry_checked_at > candidate.expires_at:
            self._record_abstain(
                state,
                cycle_id=cycle_id,
                strategy=StrategyKind.STRUCTURAL_ARBITRAGE,
                reason="CANDIDATE_EXPIRED_BEFORE_ENTRY",
                payload={
                    "candidate_id": candidate.candidate_id,
                    "observed_at": state.observed_at.isoformat(),
                    "entry_checked_at": entry_checked_at.isoformat(),
                    "expires_at": candidate.expires_at.isoformat(),
                    "label": _PAPER_LABEL,
                },
            )
            return
        up_fee = state.up_fee_schedule or state.fee_schedule
        down_fee = state.down_fee_schedule or state.fee_schedule
        if (
            state.up_book is None
            or state.down_book is None
            or up_fee is None
            or down_fee is None
        ):
            self._record_abstain(
                state,
                cycle_id=cycle_id,
                strategy=StrategyKind.STRUCTURAL_ARBITRAGE,
                reason="BOOK_OR_FEE_UNAVAILABLE_AT_ENTRY",
                payload={"candidate_id": candidate.candidate_id, "label": _PAPER_LABEL},
            )
            return
        entry_policy = PricingPolicy(
            max_book_age=_RISK_MAX_BOOK_AGE,
            max_fee_age=timedelta(seconds=30),
            slippage_buffer_bps=Decimal("10"),
            fee_buffer_bps=Decimal("500"),
        )
        try:
            simulate_depth(
                state.up_book,
                up_fee,
                side=OrderSide.BUY,
                requested_quantity=opportunity.up.requested_quantity,
                limit_price=Decimal("1"),
                role=LiquidityRole.TAKER,
                observed_at=entry_checked_at,
                policy=entry_policy,
            )
            simulate_depth(
                state.down_book,
                down_fee,
                side=OrderSide.BUY,
                requested_quantity=opportunity.down.requested_quantity,
                limit_price=Decimal("1"),
                role=LiquidityRole.TAKER,
                observed_at=entry_checked_at,
                policy=entry_policy,
            )
        except PricingUnavailableError as exc:
            self._record_abstain(
                state,
                cycle_id=cycle_id,
                strategy=StrategyKind.STRUCTURAL_ARBITRAGE,
                reason="STALE_BOOK_OR_FEE_AT_ENTRY",
                payload={
                    "candidate_id": candidate.candidate_id,
                    "entry_checked_at": entry_checked_at.isoformat(),
                    "error": _safe_error_text(exc),
                    "label": _PAPER_LABEL,
                },
            )
            return
        paper_summary = self._paper_repository.summary(now=entry_checked_at)
        capital = _paper_capital_gate(paper_summary, candidate.required_capital)
        if capital.status != "PAPER_CAPITAL_OK":
            self._record_abstain(
                state,
                cycle_id=cycle_id,
                strategy=StrategyKind.STRUCTURAL_ARBITRAGE,
                reason=capital.status,
                payload={
                    "candidate_id": candidate.candidate_id,
                    "label": _PAPER_LABEL,
                    "raw_available_capital": capital.raw_available_capital,
                    "spendable_capital": capital.spendable_capital,
                    "required_capital": str(candidate.required_capital),
                    "open_cost_basis": paper_summary.get("open_cost_basis"),
                    "known_expired_unsettled_cost_basis": paper_summary.get(
                        "known_expired_unsettled_cost_basis"
                    ),
                    "unknown_window_open_cost_basis": paper_summary.get(
                        "unknown_window_open_cost_basis"
                    ),
                },
            )
            return
        routing = route_opportunities(
            (
                RoutingOpportunity(
                    candidate,
                    market.condition_id,
                    token_ids,
                    Decimal("1"),
                    Decimal("1"),
                ),
            ),
            snapshot=self._router_snapshot_from_paper(entry_checked_at),
            available_capital=capital.spendable_decimal,
            policy=RouterPolicy(
                "v3.15.1-shadow-router",
                (
                    StrategyKind.STRUCTURAL_ARBITRAGE,
                    StrategyKind.DIRECTIONAL_EDGE,
                    StrategyKind.DUAL40,
                ),
                False,
            ),
            now=entry_checked_at,
        )
        if routing.selected is None:
            self._record_abstain(
                state,
                cycle_id=cycle_id,
                strategy=StrategyKind.STRUCTURAL_ARBITRAGE,
                reason="ROUTER_REJECTED_STRUCTURAL",
                payload={"candidate_id": candidate.candidate_id, "label": _PAPER_LABEL},
            )
            return
        risk = _risk_decision(
            candidate,
            market,
            state,
            portfolio_state=self._portfolio_state_from_paper(
                entry_checked_at, realized_pnl_key="structural_realized_pnl_today"
            ),
            approved_id=f"risk:{candidate.candidate_id}",
            assessed_at=entry_checked_at,
        )
        if not risk.approved:
            self._record_abstain(
                state,
                cycle_id=cycle_id,
                strategy=StrategyKind.STRUCTURAL_ARBITRAGE,
                reason=";".join(risk.reason_codes),
                payload={"candidate_id": candidate.candidate_id, "label": _PAPER_LABEL},
            )
            return
        submitted_at = self._clock.utc_now()
        if submitted_at > candidate.expires_at or submitted_at >= market.window_end:
            self._record_abstain(
                state,
                cycle_id=cycle_id,
                strategy=StrategyKind.STRUCTURAL_ARBITRAGE,
                reason="CANDIDATE_EXPIRED_BEFORE_SUBMIT",
                payload={
                    "candidate_id": candidate.candidate_id,
                    "submitted_at": submitted_at.isoformat(),
                    "label": _PAPER_LABEL,
                },
            )
            return
        try:
            simulate_depth(
                state.up_book,
                up_fee,
                side=OrderSide.BUY,
                requested_quantity=opportunity.shares,
                limit_price=Decimal("1"),
                role=LiquidityRole.TAKER,
                observed_at=submitted_at,
                policy=entry_policy,
            )
            simulate_depth(
                state.down_book,
                down_fee,
                side=OrderSide.BUY,
                requested_quantity=opportunity.shares,
                limit_price=Decimal("1"),
                role=LiquidityRole.TAKER,
                observed_at=submitted_at,
                policy=entry_policy,
            )
        except PricingUnavailableError as exc:
            self._record_abstain(
                state,
                cycle_id=cycle_id,
                strategy=StrategyKind.STRUCTURAL_ARBITRAGE,
                reason="STALE_BOOK_OR_FEE_BEFORE_SUBMIT",
                payload={
                    "candidate_id": candidate.candidate_id,
                    "submitted_at": submitted_at.isoformat(),
                    "error": _safe_error_text(exc),
                    "label": _PAPER_LABEL,
                },
            )
            return
        plan = build_structural_buy_merge_paper_plan(
            candidate,
            market,
            opportunity,
            risk,
            decision_id=f"decision:{candidate.candidate_id}",
            created_at=submitted_at,
        )
        filled_at = self._clock.utc_now()
        gateway = PaperGateway(self._paper_repository)
        gateway.execute_with_trade_snapshot(
            plan,
            (
                PaperFillEvidence(
                    plan.intents[0].client_order_id,
                    opportunity.up.filled_quantity,
                    opportunity.up.vwap,
                    opportunity.up.total_fee_usdc,
                    state.up_book.lineage.source_ts or state.observed_at,
                    filled_at,
                ),
                PaperFillEvidence(
                    plan.intents[1].client_order_id,
                    opportunity.down.filled_quantity,
                    opportunity.down.vwap,
                    opportunity.down.total_fee_usdc,
                    state.down_book.lineage.source_ts or state.observed_at,
                    filled_at,
                ),
            ),
            now=filled_at,
            kill_switch_active=False,
            ledger_reconciled=True,
            strategy=StrategyKind.STRUCTURAL_ARBITRAGE.value,
            asset=market.asset.value,
            horizon=market.horizon.value,
            condition_id=market.condition_id,
            side="BUY_MERGE",
            trade_payload={
                "asset": market.asset.value,
                "horizon": market.horizon.value,
                "condition_id": market.condition_id,
                "market_id": market.market_id,
                "window_start": market.window_start.isoformat(),
                "window_end": market.window_end.isoformat(),
                "observed_at": state.observed_at.isoformat(),
                "decision_at": entry_checked_at.isoformat(),
                "submitted_at": submitted_at.isoformat(),
                "filled_at": filled_at.isoformat(),
                "shares": str(opportunity.shares),
                "entry_vwap": str(opportunity.combined_price_per_share),
                "fee": str(opportunity.up.total_fee_usdc + opportunity.down.total_fee_usdc),
                "slippage": str(
                    opportunity.up.slippage_buffer_usdc + opportunity.down.slippage_buffer_usdc
                ),
                "net_edge": str(opportunity.expected_net_profit),
                "stake": str(candidate.required_capital),
                "cost_basis_usdc": str(candidate.required_capital),
                "up_token_id": token_ids[0],
                "down_token_id": token_ids[1],
                "up_shares": str(opportunity.up.filled_quantity),
                "down_shares": str(opportunity.down.filled_quantity),
                "up_vwap": str(opportunity.up.vwap),
                "down_vwap": str(opportunity.down.vwap),
                "up_fee": str(opportunity.up.total_fee_usdc),
                "down_fee": str(opportunity.down.total_fee_usdc),
                "position_status": "OPEN",
                "model_version": "MODEL_FREE",
                "label": _PAPER_LABEL,
            },
            observed_at=state.observed_at,
            decision_at=entry_checked_at,
            submitted_at=submitted_at,
            filled_at=filled_at,
        )

    def _record_abstain(
        self,
        state: ShadowMarketState,
        *,
        cycle_id: str,
        strategy: StrategyKind,
        reason: str,
        payload: Mapping[str, object],
    ) -> int:
        market = state.discovery.market if state.discovery is not None else None
        condition_id = market.condition_id if market is not None else "UNAVAILABLE"
        self._paper_repository.save_abstain(
            abstain_id=(
                f"{cycle_id}:{strategy.value}:{state.bucket.asset.value}:"
                f"{state.bucket.horizon.value}:{condition_id}:{reason}"
            ),
            strategy=strategy.value,
            asset=state.bucket.asset.value,
            horizon=state.bucket.horizon.value,
            condition_id=condition_id,
            reason=reason,
            payload=dict(payload),
            observed_at=state.observed_at,
        )
        return 1


def _structural_market_quality_reason(exc: Exception) -> str | None:
    """Map expected structural data-quality failures to fail-closed ABSTAIN reasons."""

    message = str(exc).lower()
    if isinstance(exc, PricingUnavailableError):
        if "fee" in message and "stale" in message:
            return "FEE_STALE"
        if "book" in message and "source timestamp is stale" in message:
            return "BOOK_STALE"
        if "depth" in message or "liquidity" in message:
            return "INSUFFICIENT_PAIRED_DEPTH"
        return "PRICING_UNAVAILABLE"
    if isinstance(exc, ValueError):
        if "paired books exceed maximum source-time skew" in message:
            return "PAIRED_BOOK_SOURCE_SKEW"
        if "paired books exceed maximum receive-time skew" in message:
            return "PAIRED_BOOK_RECEIVE_SKEW"
        if "paired books require source timestamps" in message:
            return "PAIRED_BOOK_SOURCE_TIMESTAMP_MISSING"
    return None


def _market_lifecycle_reason(market: Market, observed_at: datetime) -> str | None:
    require_utc("observed_at", observed_at)
    if observed_at < market.window_start:
        return "MARKET_WINDOW_NOT_STARTED"
    if observed_at >= market.window_end:
        return "MARKET_WINDOW_EXPIRED"
    return None


def _stage_record(
    stage: str,
    status: str,
    observed_at: datetime,
    *,
    error: Exception | None = None,
    reason: str | None = None,
) -> BucketPipelineStage:
    if error is not None:
        reason = _stage_failure_reason(stage, error)
    return BucketPipelineStage(
        stage=stage,
        status=status,
        observed_at=observed_at,
        error_type=type(error).__name__ if error is not None else None,
        reason=reason,
    )


def _stage_failure_reason(stage: str, exc: Exception) -> str:
    reason_stage = {
        "FEE_UP_FETCH": "FEE_FETCH",
        "FEE_DOWN_FETCH": "FEE_FETCH",
        "FEE_UP_PARSE": "FEE_PARSE",
        "FEE_DOWN_PARSE": "FEE_PARSE",
    }.get(stage, stage)
    if isinstance(exc, MarketDataSchemaError):
        return f"MARKET_DATA_SCHEMA_ERROR:{reason_stage}"
    if isinstance(exc, MarketDataError):
        return f"MARKET_DATA_ERROR:{reason_stage}"
    if isinstance(exc, PricingUnavailableError):
        return f"PRICING_UNAVAILABLE:{reason_stage}"
    if isinstance(exc, TimeoutError):
        return f"TRANSPORT_TIMEOUT:{reason_stage}"
    return f"PUBLIC_DATA_UNAVAILABLE:{reason_stage}"


def _is_expected_market_data_failure(exc: Exception) -> bool:
    return isinstance(
        exc,
        (
            MarketDataError,
            PricingUnavailableError,
            TimeoutError,
            aiohttp.ClientError,
        ),
    )


def _first_failure_reason(stages: Sequence[BucketPipelineStage]) -> str | None:
    for stage in stages:
        if stage.status == "FAIL":
            return stage.reason or f"STAGE_FAILED:{stage.stage}"
    return None


def _latest_stage_reason(stages: Sequence[BucketPipelineStage], stage_name: str) -> str | None:
    for stage in reversed(stages):
        if stage.stage == stage_name and stage.status == "FAIL":
            return stage.reason
    return None


def _shared_fee_schedule(
    up_fee: FeeSchedule | None, down_fee: FeeSchedule | None
) -> FeeSchedule | None:
    if up_fee is None or down_fee is None:
        return None
    if (
        up_fee.taker_base_bps != down_fee.taker_base_bps
        or up_fee.taker_fee_mode != down_fee.taker_fee_mode
        or up_fee.rate != down_fee.rate
        or up_fee.exponent != down_fee.exponent
        or up_fee.schedule_version != down_fee.schedule_version
        or up_fee.market_category != down_fee.market_category
    ):
        return None
    return up_fee


def _pipeline_payload(state: ShadowMarketState) -> dict[str, object]:
    market = state.discovery.market if state.discovery is not None else None
    by_stage = {stage.stage: stage for stage in state.pipeline_stages}
    return {
        "label": _PAPER_LABEL,
        "asset": state.bucket.asset.value,
        "horizon": state.bucket.horizon.value,
        "latest_observed_at": state.observed_at.isoformat(),
        "market_id": market.market_id if market is not None else None,
        "condition_id": market.condition_id if market is not None else None,
        "unavailable_reason": state.unavailable_reason,
        "discovery_status": _combined_status(by_stage, ("GAMMA_FETCH", "GAMMA_PARSE")),
        "discovery_error": _combined_error(by_stage, ("GAMMA_FETCH", "GAMMA_PARSE")),
        "book_status": _combined_status(
            by_stage,
            (
                "CLOB_UP_BOOK_FETCH",
                "CLOB_UP_BOOK_PARSE",
                "CLOB_DOWN_BOOK_FETCH",
                "CLOB_DOWN_BOOK_PARSE",
            ),
        ),
        "book_error": _combined_error(
            by_stage,
            (
                "CLOB_UP_BOOK_FETCH",
                "CLOB_UP_BOOK_PARSE",
                "CLOB_DOWN_BOOK_FETCH",
                "CLOB_DOWN_BOOK_PARSE",
            ),
        ),
        "fee_status": _combined_status(
            by_stage,
            ("FEE_UP_FETCH", "FEE_UP_PARSE", "FEE_DOWN_FETCH", "FEE_DOWN_PARSE"),
        ),
        "fee_error": _combined_error(
            by_stage,
            ("FEE_UP_FETCH", "FEE_UP_PARSE", "FEE_DOWN_FETCH", "FEE_DOWN_PARSE"),
        ),
        "proxy_status": _combined_status(
            by_stage,
            (
                "BINANCE_DEPTH_FETCH",
                "BINANCE_DEPTH_PARSE",
                "BINANCE_TRADE_FETCH",
                "BINANCE_TRADE_PARSE",
            ),
        ),
        "proxy_error": _combined_error(
            by_stage,
            (
                "BINANCE_DEPTH_FETCH",
                "BINANCE_DEPTH_PARSE",
                "BINANCE_TRADE_FETCH",
                "BINANCE_TRADE_PARSE",
            ),
        ),
        "official_status": "OFFICIAL_REFERENCE_READY"
        if state.official_reference is not None
        else "OFFICIAL_REFERENCE_UNAVAILABLE",
        "live_official_stream_ready": state.live_official_stream_ready,
        "ptb_ready": state.price_to_beat is not None,
        "ptb_status": state.ptb_status,
        "ptb_reason": state.ptb_reason,
        "ptb_value": str(state.price_to_beat.value) if state.price_to_beat is not None else None,
        "ptb_effective_time": state.price_to_beat.reference.effective_ts.isoformat()
        if state.price_to_beat is not None
        else None,
        "feature_status": state.feature_status,
        "feature_diagnostics": dict(state.feature_diagnostics or {}),
        "feature_integrity_comparison": dict(state.feature_integrity_comparison or {}),
        "feature_error": _combined_error(by_stage, ("FEATURE_BUILD",)),
        "chainlink": dict(state.chainlink_status or {}),
        "binance_hourly": dict(state.binance_hourly_status or {}),
        "pipeline_stages": [stage.as_dict() for stage in state.pipeline_stages],
        "real_order_submission": False,
    }


def _combined_status(
    by_stage: Mapping[str, BucketPipelineStage], stage_names: Sequence[str]
) -> str:
    selected = [by_stage[name] for name in stage_names if name in by_stage]
    if not selected:
        return "NOT_RUN"
    if any(stage.status == "FAIL" for stage in selected):
        return "FAILED"
    if any(stage.status == "SKIPPED" for stage in selected):
        return "SKIPPED"
    return "READY"


def _combined_error(
    by_stage: Mapping[str, BucketPipelineStage], stage_names: Sequence[str]
) -> str | None:
    for name in stage_names:
        stage = by_stage.get(name)
        if stage is not None and stage.status in {"FAIL", "SKIPPED"}:
            return stage.reason
    return None


_COMPARATOR_DELTA_FIELDS = (
    "short_return",
    "medium_return",
    "momentum",
    "realized_volatility",
    "volatility_acceleration",
    "trade_imbalance",
    "external_book_imbalance",
    "microprice_distance",
    "flip_rate",
    "signal_stability",
    "regime_score",
)


def _feature_delta_payload(
    legacy_features: FeatureVector | None,
    diagnostic_features: FeatureVector | None,
) -> dict[str, object]:
    if legacy_features is None or diagnostic_features is None:
        return {
            "status": "FEATURE_COMPARISON_UNAVAILABLE",
            "features": {},
        }
    legacy_values = {feature.name: feature.value for feature in legacy_features.features}
    diagnostic_values = {
        feature.name: feature.value for feature in diagnostic_features.features
    }
    deltas: dict[str, object] = {}
    for field in _COMPARATOR_DELTA_FIELDS:
        legacy_value = legacy_values.get(field)
        diagnostic_value = diagnostic_values.get(field)
        if legacy_value is None or diagnostic_value is None:
            deltas[field] = {
                "legacy": None if legacy_value is None else str(legacy_value),
                "diagnostic": None
                if diagnostic_value is None
                else str(diagnostic_value),
                "absolute_delta": None,
            }
            continue
        deltas[field] = {
            "legacy": str(legacy_value),
            "diagnostic": str(diagnostic_value),
            "absolute_delta": str(abs(legacy_value - diagnostic_value)),
        }
    return {
        "status": "FEATURE_COMPARISON_READY",
        "features": deltas,
    }


def _reason_changed(legacy_reason: str, diagnostic_reason: str, reason: str) -> bool:
    return (legacy_reason == reason) != (diagnostic_reason == reason)


def new_evidence_window(
    *,
    aws_user_id: str,
    aws_account: str,
    aws_arn: str,
    started_at: datetime,
    commit: str,
) -> EvidenceWindow:
    fingerprint = EvidenceFingerprint(
        code_commit=commit,
        strategy_version="v3.15.1-real-shadow",
        model_version="v3.8-unpromoted",
        calibration_version="v3.8-unpromoted",
        feature_schema_version=_DIRECTIONAL_FEATURE_SCHEMA_VERSION,
        risk_policy_version="v3.9-risk",
        router_policy_version="v3.10-router",
        execution_policy_version="v3.11-paper",
        config_hash="paper-real-shadow-v3.15.1",
        artifact_hashes=(),
    )
    return EvidenceWindow(
        window_id=f"real-shadow:{commit[:12]}:{int(started_at.timestamp())}",
        started_at=started_at,
        fingerprint=fingerprint,
        aws_identity=AWSIdentityEvidence(aws_user_id, aws_account, aws_arn, started_at),
    )


def _shadow_startup_log(
    *, status: str, diagnostic: ShadowStartupStorageDiagnostic, process_name: str
) -> None:
    payload = diagnostic.as_dict() | {
        "status": status,
        "process_name": process_name,
        "pid": os.getpid(),
    }
    print(
        f"shadow_startup_storage={json.dumps(payload, sort_keys=True)}",
        file=sys.stderr,
        flush=True,
    )


def _shadow_runtime_log(event: str, **payload: object) -> None:
    safe_payload = {
        "event": event,
        "pid": os.getpid(),
    } | payload
    print(
        f"shadow_runtime={json.dumps(safe_payload, sort_keys=True, default=str)}",
        file=sys.stderr,
        flush=True,
    )


def _prepare_shadow_evidence_startup(
    *,
    shadow: SQLiteShadowRepository,
    evidence_window: EvidenceWindow,
    payload: Mapping[str, object],
    deadline_seconds: float = 30.0,
    process_name: str = "shadow-daemon",
) -> None:
    schema_diagnostic = shadow.initialize_for_startup(deadline_seconds=deadline_seconds)
    _shadow_startup_log(
        status="STORAGE_SCHEMA_READY",
        diagnostic=schema_diagnostic,
        process_name=process_name,
    )
    window_diagnostic = shadow.save_window_once_for_startup(
        window_id=evidence_window.window_id,
        payload=payload,
        started_at=evidence_window.started_at,
        deadline_seconds=deadline_seconds,
    )
    _shadow_startup_log(
        status="STORAGE_READY",
        diagnostic=window_diagnostic,
        process_name=process_name,
    )


async def run_daemon(
    *,
    data_dir: Path,
    report_dir: Path,
    aws_user_id: str,
    aws_account: str,
    aws_arn: str,
    commit: str,
    once: bool,
    poll_seconds: float,
    model_artifact_dir: Path | None = None,
    promotion_store_path: Path | None = None,
) -> ShadowCycleResult | None:
    if TradingMode.PAPER.value != APP_MODE or LIVE_TRADING_ENABLED or LIVE_AUTO_ARM:
        raise RuntimeError("shadow daemon requires PAPER defaults and LIVE disabled/unarmed")
    data_dir.mkdir(parents=True, exist_ok=True)
    report_dir.mkdir(parents=True, exist_ok=True)
    if commit == "unknown":
        commit = _git_commit()
    clock = SystemClock()
    started_at = clock.utc_now()
    evidence_window = new_evidence_window(
        aws_user_id=aws_user_id,
        aws_account=aws_account,
        aws_arn=aws_arn,
        started_at=started_at,
        commit=commit,
    )
    paper = SQLitePaperRepository(data_dir / "paper.sqlite3")
    shadow = SQLiteShadowRepository(data_dir / "shadow_evidence.sqlite3")
    directional_corpus = SQLiteDirectionalCorpusRepository(data_dir / "directional_corpus.sqlite3")
    ptb_repository = SQLitePriceToBeatRepository(data_dir / "price_to_beat.sqlite3")
    paper.initialize()
    directional_corpus.initialize()
    ptb_repository.initialize()
    _prepare_shadow_evidence_startup(
        shadow=shadow,
        evidence_window=evidence_window,
        payload=evidence_window.as_dict()
        | {"previous_report_only_window_invalid_for_strategy_burn_in": True},
    )
    _shadow_runtime_log(
        "SHADOW_POST_STARTUP_INIT_START",
        window_id=evidence_window.window_id,
        code_commit=commit,
    )
    async with PublicTransport(timeout_seconds=15) as transport:
        _shadow_runtime_log(
            "SHADOW_PUBLIC_TRANSPORT_READY",
            window_id=evidence_window.window_id,
            code_commit=commit,
        )
        polybolt_credentials = PolyBoltCredentials.from_env()
        chainlink_provider_mode = os.environ.get("DIRECTION_ENGINE_CHAINLINK_PROVIDER", "auto")
        chainlink = ChainlinkTwapCollector(
            transport,
            clock,
            provider_mode=chainlink_provider_mode,
            polybolt_credentials=polybolt_credentials,
        )
        binance_hourly = BinanceHourlyOfficialCollector(transport, clock)
        ptb_policy = ReferenceFreshnessPolicy(
            max_source_age=timedelta(seconds=120),
            max_receive_latency=timedelta(seconds=120),
            boundary_tolerance=timedelta(seconds=90),
        )
        official_ptb = OfficialPriceToBeatService(
            repository=ptb_repository,
            chainlink=chainlink,
            binance_hourly=binance_hourly,
            policy=ptb_policy,
        )
        feature_state = ExternalTemporalState(
            max_age=timedelta(seconds=180),
            minimum_points=3,
            minimum_span=timedelta(seconds=60),
            deduplicate_source_identities=True,
        )
        diagnostic_feature_state = ExternalTemporalState(
            max_age=timedelta(seconds=180),
            minimum_points=3,
            minimum_span=timedelta(seconds=60),
            deduplicate_source_identities=True,
        )
        binance_collector = BinanceExternalCollector(
            transport,
            clock,
            feature_state=feature_state,
            diagnostic_feature_state=diagnostic_feature_state,
        )
        settlement_service = PaperSettlementService(
            paper_repository=paper,
            corpus_repository=directional_corpus,
            resolver=GammaOfficialSettlementResolver(transport, clock),
            clock=clock,
            max_trades_per_pass=5,
            max_corpus_label_conditions_per_pass=15,
        )
        data_client = PublicShadowDataClient(
            transport,
            clock,
            official_ptb=official_ptb,
            feature_state=feature_state,
            diagnostic_feature_state=diagnostic_feature_state,
            binance_collector=binance_collector,
        )
        _shadow_runtime_log(
            "SHADOW_DAEMON_CONSTRUCT_START",
            window_id=evidence_window.window_id,
            code_commit=commit,
        )
        daemon = ShadowDaemon(
            data_client=data_client,
            paper_repository=paper,
            shadow_repository=shadow,
            evidence_window=evidence_window,
            report_dir=report_dir,
            directional_corpus_repository=directional_corpus,
            settlement_service=settlement_service,
            clock=clock,
            poll_seconds=poll_seconds,
            settlement_interval_seconds=_SETTLEMENT_AND_REPORT_INTERVAL_SECONDS,
            model_artifact_dir=model_artifact_dir,
            promotion_store_path=promotion_store_path,
            shadow_retention_hours=_resolve_shadow_retention_hours(),
        )
        _shadow_runtime_log(
            "SHADOW_DAEMON_CONSTRUCT_DONE",
            window_id=evidence_window.window_id,
            code_commit=commit,
        )
        collector_stop = asyncio.Event()
        collector_task = asyncio.create_task(chainlink.run(collector_stop))
        if once:
            try:
                _shadow_runtime_log(
                    "SHADOW_ONCE_CYCLE_STARTING",
                    window_id=evidence_window.window_id,
                    code_commit=commit,
                )
                return await daemon.run_once()
            finally:
                collector_stop.set()
                collector_task.cancel()
                with suppress(asyncio.CancelledError):
                    await collector_task
        binance_task = asyncio.create_task(
            binance_collector.run(collector_stop), name="binance-external-collector"
        )
        stop = asyncio.Event()
        scheduler = PTBBoundaryScheduler(
            discovery_client=data_client,
            official_ptb=official_ptb,
            shadow_repository=shadow,
            evidence_window_id=evidence_window.window_id,
            clock=clock,
            policy=ptb_policy,
        )
        loop = asyncio.get_running_loop()
        for item in (signal.SIGINT, signal.SIGTERM):
            with suppress(NotImplementedError):
                loop.add_signal_handler(item, stop.set)
        _shadow_runtime_log(
            "SHADOW_FIRST_CYCLE_STARTING",
            window_id=evidence_window.window_id,
            code_commit=commit,
        )
        await daemon.run_once()
        _shadow_runtime_log(
            "SHADOW_FIRST_CYCLE_DONE",
            window_id=evidence_window.window_id,
            code_commit=commit,
        )
        daemon_task = asyncio.create_task(daemon.run_forever(stop), name="shadow-daemon")
        scheduler_task = asyncio.create_task(
            scheduler.run(stop), name="ptb-boundary-scheduler"
        )
        try:
            done, pending = await asyncio.wait(
                {daemon_task, scheduler_task}, return_when=asyncio.FIRST_EXCEPTION
            )
            for task in done:
                if task.cancelled():
                    continue
                exc = task.exception()
                if exc is not None:
                    stop.set()
                    raise exc
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
        finally:
            stop.set()
            await scheduler.cancel()
            collector_stop.set()
            collector_task.cancel()
            binance_task.cancel()
            for task in (daemon_task, scheduler_task):
                if not task.done():
                    task.cancel()
            await asyncio.gather(daemon_task, scheduler_task, return_exceptions=True)
            with suppress(asyncio.CancelledError):
                await collector_task
            with suppress(asyncio.CancelledError):
                await binance_task
    return None


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--data-dir", default=os.environ.get("RUNTIME_DATA_DIR", "runtime/data"))
    parser.add_argument(
        "--report-dir", default=os.environ.get("RUNTIME_REPORT_DIR", "runtime/reports")
    )
    parser.add_argument(
        "--artifact-dir",
        default=os.environ.get("RUNTIME_MODEL_ARTIFACT_DIR", "runtime/model_artifacts"),
    )
    parser.add_argument(
        "--promotion-store",
        default=os.environ.get("RUNTIME_PROMOTION_STORE", None),
    )
    parser.add_argument("--aws-user-id", required=True)
    parser.add_argument("--aws-account", required=True)
    parser.add_argument("--aws-arn", required=True)
    parser.add_argument("--commit", default=os.environ.get("GIT_COMMIT", "unknown"))
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--poll-seconds", type=float, default=5.0)
    args = parser.parse_args()
    artifact_dir = Path(args.artifact_dir)
    promotion_store = (
        Path(args.promotion_store)
        if args.promotion_store
        else artifact_dir / "promotions.json"
    )
    result = asyncio.run(
        run_daemon(
            data_dir=Path(args.data_dir),
            report_dir=Path(args.report_dir),
            aws_user_id=args.aws_user_id,
            aws_account=args.aws_account,
            aws_arn=args.aws_arn,
            commit=args.commit,
            once=args.once,
            poll_seconds=args.poll_seconds,
            model_artifact_dir=artifact_dir,
            promotion_store_path=promotion_store,
        )
    )
    if result is not None:
        print(json.dumps(result.as_dict(), sort_keys=True))


def _checkpoint_valuation_pricing(
    state: ShadowMarketState,
    *,
    up_pricing: DepthSimulation | None,
    down_pricing: DepthSimulation | None,
    pricing_status: str | None,
) -> dict[str, object]:
    """Capture checkpoint-time two-sided CLOB valuation metadata separately from features."""

    up_bid = state.up_book.bids[0].price if state.up_book and state.up_book.bids else None
    up_ask = state.up_book.asks[0].price if state.up_book and state.up_book.asks else None
    down_bid = state.down_book.bids[0].price if state.down_book and state.down_book.bids else None
    down_ask = state.down_book.asks[0].price if state.down_book and state.down_book.asks else None
    up_mid = (up_bid + up_ask) / Decimal("2") if up_bid is not None and up_ask is not None else None
    down_mid = (
        (down_bid + down_ask) / Decimal("2")
        if down_bid is not None and down_ask is not None
        else None
    )
    up_spread = up_ask - up_bid if up_bid is not None and up_ask is not None else None
    down_spread = down_ask - down_bid if down_bid is not None and down_ask is not None else None
    implied_p_up_mid: Decimal | None = None
    if up_mid is not None and down_mid is not None:
        total_mid = up_mid + down_mid
        if total_mid > Decimal("0"):
            implied_p_up_mid = up_mid / total_mid
    elif up_mid is not None:
        implied_p_up_mid = up_mid
    elif down_mid is not None:
        implied_p_up_mid = Decimal("1") - down_mid
    up_fee = state.up_fee_schedule or state.fee_schedule
    down_fee = state.down_fee_schedule or state.fee_schedule
    ref_fee = up_fee or down_fee
    ref_pricing = up_pricing or down_pricing
    fee_mode = ref_fee.taker_fee_mode if ref_fee is not None else None
    return {
        "pricing_status": pricing_status,
        "up_best_bid": str(up_bid) if up_bid is not None else None,
        "up_best_ask": str(up_ask) if up_ask is not None else None,
        "up_mid": str(up_mid) if up_mid is not None else None,
        "up_all_in_cost": _pricing_cost_payload(up_pricing),
        "up_fill_fraction": str(up_pricing.fill_fraction) if up_pricing is not None else None,
        "up_spread": str(up_spread) if up_spread is not None else None,
        "up_executable_depth": (
            str(up_pricing.executable_depth) if up_pricing is not None else None
        ),
        "down_best_bid": str(down_bid) if down_bid is not None else None,
        "down_best_ask": str(down_ask) if down_ask is not None else None,
        "down_mid": str(down_mid) if down_mid is not None else None,
        "down_all_in_cost": _pricing_cost_payload(down_pricing),
        "down_fill_fraction": str(down_pricing.fill_fraction) if down_pricing is not None else None,
        "down_spread": str(down_spread) if down_spread is not None else None,
        "down_executable_depth": (
            str(down_pricing.executable_depth) if down_pricing is not None else None
        ),
        "implied_p_up_mid": str(implied_p_up_mid) if implied_p_up_mid is not None else None,
        "fee_formula_mode": fee_mode,
        "fee_formula_version": (
            ref_pricing.fee_formula_version if ref_pricing is not None else None
        ),
        "fee_schedule_version": ref_fee.schedule_version if ref_fee is not None else None,
        "fee_market_category": ref_fee.market_category if ref_fee is not None else None,
        "fee_rate": str(ref_fee.rate) if ref_fee is not None and ref_fee.rate is not None else None,
        "fee_exponent": (
            str(ref_fee.exponent)
            if ref_fee is not None and ref_fee.exponent is not None
            else None
        ),
        "fee_effective_from": (
            ref_fee.effective_from.isoformat()
            if ref_fee is not None and ref_fee.effective_from is not None
            else None
        ),
        "fee_buffer_bps": (
            str(ref_pricing.fee_buffer_bps) if ref_pricing is not None else None
        ),
        "up_taker_base_bps": str(up_fee.taker_base_bps) if up_fee is not None else None,
        "down_taker_base_bps": str(down_fee.taker_base_bps) if down_fee is not None else None,
    }


def _risk_decision(
    candidate: StrategyCandidate,
    market: Market,
    state: ShadowMarketState,
    *,
    portfolio_state: PortfolioState | None = None,
    approved_id: str,
    pricing: DepthSimulation | None = None,
    required_shares: Decimal | None = None,
    assessed_at: datetime | None = None,
) -> RiskDecision:
    effective_assessed_at = assessed_at if assessed_at is not None else state.observed_at
    paper_equity = Decimal(PAPER_INITIAL_EQUITY_USDC)
    liquidity = _build_risk_liquidity_evidence(
        candidate=candidate,
        state=state,
        pricing=pricing,
        required_shares=required_shares,
        assessed_at=effective_assessed_at,
    )
    max_total_exposure = paper_equity * _PAPER_MAX_OPEN_EXPOSURE_RATIO
    max_per_asset = paper_equity * _RISK_MAX_PER_ASSET_EXPOSURE_RATIO
    max_per_horizon = paper_equity * _RISK_MAX_PER_HORIZON_EXPOSURE_RATIO
    max_daily_loss = paper_equity * _RISK_MAX_DAILY_LOSS_RATIO
    max_drawdown = paper_equity * _PAPER_DRAWDOWN_BRAKE_RATIO
    max_directional_stake = min(
        _RISK_MAX_DIRECTIONAL_STAKE_CAP_USDC,
        max(Decimal("1.00"), paper_equity * _RISK_MAX_DIRECTIONAL_STAKE_EQUITY_RATIO),
    )
    return assess_candidate(
        candidate,
        asset=market.asset,
        horizon=market.horizon,
        liquidity=liquidity,
        state=portfolio_state
        or PortfolioState(
            paper_equity,
            (),
            Decimal("0"),
            Decimal("0"),
            0,
            None,
            False,
            True,
            effective_assessed_at,
        ),
        policy=RiskPolicy(
            maximum_positions=_PAPER_MAX_OPEN_DIRECTIONAL_POSITIONS,
            maximum_total_exposure=max_total_exposure,
            maximum_per_asset_exposure=max_per_asset,
            maximum_per_horizon_exposure=max_per_horizon,
            maximum_crypto_cluster_exposure=max_total_exposure,
            maximum_overlapping_positions_per_asset=_PAPER_MAX_OPEN_DIRECTIONAL_POSITIONS_PER_ASSET,
            maximum_directional_stake=max_directional_stake,
            maximum_daily_loss=max_daily_loss,
            maximum_drawdown=max_drawdown,
            consecutive_loss_limit=_DIRECTIONAL_CONSECUTIVE_LOSS_LIMIT,
            maximum_state_age=_RISK_MAX_STATE_AGE,
            maximum_book_age=_RISK_MAX_BOOK_AGE,
            maximum_spread=_RISK_MAX_SPREAD,
            maximum_price_impact=_RISK_MAX_PRICE_IMPACT,
            minimum_depth_persistence=Decimal("0"),
            minimum_persistence_observations=1,
        ),
        assessed_at=effective_assessed_at,
        risk_decision_id=approved_id,
    )


def _build_risk_liquidity_evidence(
    *,
    candidate: StrategyCandidate,
    state: ShadowMarketState,
    pricing: DepthSimulation | None,
    required_shares: Decimal | None,
    assessed_at: datetime | None = None,
) -> LiquidityEvidence | None:
    reference_now = assessed_at if assessed_at is not None else state.observed_at
    if candidate.strategy is StrategyKind.DIRECTIONAL_EDGE:
        if candidate.outcome_side is OutcomeSide.DOWN:
            book = state.down_book
            fee = state.down_fee_schedule or state.fee_schedule
        else:
            book = state.up_book
            fee = state.up_fee_schedule or state.fee_schedule
        if book is None or not book.asks or not book.bids:
            return None
        book_ts = book.lineage.source_ts or book.lineage.recv_ts
        if book_ts > reference_now:
            observed_at = book_ts
            source_age = timedelta(0)
        else:
            observed_at = reference_now
            source_age = max(
                reference_now - book_ts,
                max(timedelta(0), reference_now - book.lineage.recv_ts),
            )
        spread = max(Decimal("0"), min(Decimal("1"), book.asks[0].price - book.bids[0].price))
        ask_depth = sum((level.quantity for level in book.asks), Decimal("0"))
        executable_depth = pricing.executable_depth if pricing is not None else ask_depth
        if required_shares is not None and required_shares > Decimal("0"):
            req_depth = required_shares
        elif pricing is not None and pricing.requested_quantity > Decimal("0"):
            req_depth = pricing.requested_quantity
        else:
            req_depth = max(Decimal("1"), book.minimum_order_size)
        raw_impact = (
            pricing.depth_impact_per_share
            if pricing is not None and pricing.depth_impact_per_share is not None
            else Decimal("0")
        )
        price_impact = max(Decimal("0"), min(Decimal("1"), raw_impact))
        return LiquidityEvidence(
            observed_at=observed_at,
            source_age=source_age,
            spread=spread,
            executable_depth=executable_depth,
            required_depth=req_depth,
            price_impact=price_impact,
            persistence_ratio=Decimal("1"),
            persistence_observations=1,
            sequence_valid=True,
            transport_healthy=True,
            fee_schedule_available=fee is not None,
        )

    # Structural / two-leg strategies must verify both UP and DOWN books conservatively
    up_book = state.up_book
    down_book = state.down_book
    up_fee = state.up_fee_schedule or state.fee_schedule
    down_fee = state.down_fee_schedule or state.fee_schedule
    if (
        up_book is None
        or down_book is None
        or not up_book.asks
        or not up_book.bids
        or not down_book.asks
        or not down_book.bids
    ):
        return None
    up_ts = up_book.lineage.source_ts or up_book.lineage.recv_ts
    down_ts = down_book.lineage.source_ts or down_book.lineage.recv_ts
    latest_ts = max(up_ts, down_ts)
    if latest_ts > reference_now:
        observed_at = latest_ts
        source_age = timedelta(0)
    else:
        observed_at = reference_now
        source_age = max(reference_now - up_ts, reference_now - down_ts)
    up_spread = max(Decimal("0"), min(Decimal("1"), up_book.asks[0].price - up_book.bids[0].price))
    down_spread = max(
        Decimal("0"), min(Decimal("1"), down_book.asks[0].price - down_book.bids[0].price)
    )
    up_ask_depth = sum((level.quantity for level in up_book.asks), Decimal("0"))
    down_ask_depth = sum((level.quantity for level in down_book.asks), Decimal("0"))
    req_depth = (
        required_shares
        if required_shares is not None and required_shares > Decimal("0")
        else max(Decimal("1"), up_book.minimum_order_size, down_book.minimum_order_size)
    )
    return LiquidityEvidence(
        observed_at=observed_at,
        source_age=source_age,
        spread=max(up_spread, down_spread),
        executable_depth=min(up_ask_depth, down_ask_depth),
        required_depth=req_depth,
        price_impact=Decimal("0"),
        persistence_ratio=Decimal("1"),
        persistence_observations=1,
        sequence_valid=True,
        transport_healthy=True,
        fee_schedule_available=(up_fee is not None and down_fee is not None),
    )


def _feature_vector_payload(features: FeatureVector | None) -> dict[str, object] | None:
    if features is None:
        return None
    return {
        "market_id": features.market_id,
        "asset": features.asset.value,
        "horizon": features.horizon.value,
        "feature_set_version": features.feature_set_version,
        "generated_at": features.generated_at.isoformat(),
        "features": [
            {
                "name": item.name,
                "value": str(item.value),
                "source": item.source,
                "source_ts": item.source_ts.isoformat(),
            }
            for item in features.features
        ],
    }


def _pricing_cost_payload(pricing: DepthSimulation | None) -> str | None:
    """Return executable all-in cost only for complete fills (EXTRA-1)."""

    if (
        pricing is None
        or pricing.fill_fraction != Decimal("1")
        or pricing.all_in_cost_per_share is None
    ):
        return None
    return str(pricing.all_in_cost_per_share)


def _pricing_cost_float(pricing: DepthSimulation | None) -> float | None:
    """Return float executable all-in cost only for complete fills (EXTRA-1)."""

    if (
        pricing is None
        or pricing.fill_fraction != Decimal("1")
        or pricing.all_in_cost_per_share is None
    ):
        return None
    value = float(pricing.all_in_cost_per_share)
    return value if 0 < value < 1 else None


def _optional_float(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (float, int, Decimal)):
        return None
    result = float(value)
    return result if result == result and result not in (float("inf"), float("-inf")) else None


def _p2_3_sol5m_feature_row(features: FeatureVector) -> tuple[float, ...] | None:
    if features.feature_set_version != _DIRECTIONAL_FEATURE_SCHEMA_VERSION:
        return None
    values = {item.name: item.value for item in features.features}
    row: list[float] = []
    for name in P2_3_SOL5M_FEATURE_NAMES:
        value = values.get(name)
        if value is None:
            return None
        numeric = float(value)
        if numeric != numeric or numeric in (float("inf"), float("-inf")):
            return None
        row.append(numeric)
    return tuple(row)


def _prospective_pricing_status(
    *,
    directional_pricing_status: str,
    up_cost: float | None,
    down_cost: float | None,
) -> tuple[str, str | None]:
    if directional_pricing_status != "EXECUTABLE_PRICE_READY":
        return "EXECUTABLE_PRICING_UNAVAILABLE", directional_pricing_status
    if up_cost is None and down_cost is None:
        return "BOTH_SIDE_PRICING_MISSING", "BOTH_SIDE_EXECUTABLE_COST_MISSING"
    if up_cost is None or down_cost is None:
        return "ONE_SIDE_PRICING_MISSING", "ONE_SIDE_EXECUTABLE_COST_MISSING"
    return "CHECKPOINT_EXECUTABLE_PRICING_READY", None


def _prospective_pricing_diagnostics(
    *,
    observed_at: datetime,
    up_book: PolymarketBook | None,
    down_book: PolymarketBook | None,
    up_fee: FeeSchedule | None,
    down_fee: FeeSchedule | None,
    up_pricing: DepthSimulation | None,
    down_pricing: DepthSimulation | None,
    directional_pricing_status: str,
) -> dict[str, object]:
    requested_quantity = None
    if up_book is not None and down_book is not None:
        requested_quantity = str(
            max(up_book.minimum_order_size, down_book.minimum_order_size, Decimal("1"))
        )
    return {
        "directional_pricing_status": directional_pricing_status,
        "requested_quantity": requested_quantity,
        "up": _prospective_side_pricing_diagnostic(
            observed_at=observed_at,
            book=up_book,
            fee=up_fee,
            pricing=up_pricing,
            directional_pricing_status=directional_pricing_status,
        ),
        "down": _prospective_side_pricing_diagnostic(
            observed_at=observed_at,
            book=down_book,
            fee=down_fee,
            pricing=down_pricing,
            directional_pricing_status=directional_pricing_status,
        ),
    }


def _prospective_side_pricing_diagnostic(
    *,
    observed_at: datetime,
    book: PolymarketBook | None,
    fee: FeeSchedule | None,
    pricing: DepthSimulation | None,
    directional_pricing_status: str,
) -> dict[str, object]:
    reason = _prospective_side_pricing_reason(
        book=book,
        fee=fee,
        pricing=pricing,
        directional_pricing_status=directional_pricing_status,
    )
    return {
        "reason": reason,
        "token_id": None if book is None else book.token_id,
        "bid_level_count": None if book is None else len(book.bids),
        "ask_level_count": None if book is None else len(book.asks),
        "executable_depth": None if pricing is None else str(pricing.executable_depth),
        "filled_quantity": None if pricing is None else str(pricing.filled_quantity),
        "fill_fraction": None if pricing is None else str(pricing.fill_fraction),
        "all_in_cost_per_share": None
        if pricing is None or pricing.all_in_cost_per_share is None
        else str(pricing.all_in_cost_per_share),
        "book_source_age_seconds": _lineage_age_seconds(
            observed_at, None if book is None else book.lineage.source_ts
        ),
        "book_receive_age_seconds": _lineage_age_seconds(
            observed_at, None if book is None else book.lineage.recv_ts
        ),
        "fee_source_age_seconds": _lineage_age_seconds(
            observed_at, None if fee is None else fee.lineage.source_ts
        ),
        "fee_receive_age_seconds": _lineage_age_seconds(
            observed_at, None if fee is None else fee.lineage.recv_ts
        ),
    }


def _prospective_side_pricing_reason(
    *,
    book: PolymarketBook | None,
    fee: FeeSchedule | None,
    pricing: DepthSimulation | None,
    directional_pricing_status: str,
) -> str:
    if book is None:
        return "TOKEN_MAPPING_MISSING"
    if fee is None:
        return "FEE_UNAVAILABLE"
    if "stale" in directional_pricing_status.lower():
        return "STALE_BOOK" if "book" in directional_pricing_status.lower() else "FEE_UNAVAILABLE"
    if pricing is not None and pricing.all_in_cost_per_share is not None:
        if pricing.fill_fraction != Decimal("1"):
            return "PARTIAL_FILL_DEPTH_INSUFFICIENT"
        return "READY"
    if not book.asks:
        return "NO_ASK_DEPTH"
    if pricing is not None and pricing.filled_quantity <= Decimal("0"):
        return "NO_ASK_DEPTH"
    if directional_pricing_status.startswith("EXECUTABLE_PRICE_UNAVAILABLE"):
        return "UNKNOWN"
    return "PARSE_EMPTY"


def _lineage_age_seconds(observed_at: datetime, timestamp: datetime | None) -> float | None:
    if timestamp is None:
        return None
    return max(0.0, (observed_at - timestamp).total_seconds())


def _price_to_beat_payload(record: PriceToBeatRecord | None) -> dict[str, object] | None:
    if record is None:
        return None
    return {
        "condition_id": record.condition_id,
        "persistence_id": record.persistence_id,
        "value": str(record.value),
        "reference_id": record.reference.reference_id,
        "reference_source": record.reference.source,
        "effective_ts": record.reference.effective_ts.isoformat(),
        "established_at": record.established_at.isoformat(),
    }


def _safe_error_text(exc: Exception) -> str:
    text = str(exc).replace("\r", " ").replace("\n", " ").strip()
    return text or type(exc).__name__


def _payload_datetime(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return parsed.astimezone(UTC)


def _paper_cooldown_until(
    summary: Mapping[str, object], consecutive_losses: int
) -> datetime | None:
    if consecutive_losses < _DIRECTIONAL_CONSECUTIVE_LOSS_LIMIT:
        return None
    last_successful_settlement_at = _payload_datetime(
        summary.get("last_successful_settlement_at")
    )
    if last_successful_settlement_at is None:
        return None
    return last_successful_settlement_at + _PAPER_CONSECUTIVE_LOSS_COOLDOWN


def _portfolio_risk_diagnostics(
    portfolio_state: PortfolioState,
    risk_reasons: tuple[str, ...],
    observed_at: datetime,
) -> dict[str, object]:
    cooldown_until = portfolio_state.cooldown_until
    cooldown_remaining_seconds = 0
    last_successful_settlement_at = None
    if cooldown_until is not None:
        last_successful_settlement_at = cooldown_until - _PAPER_CONSECUTIVE_LOSS_COOLDOWN
        if cooldown_until > observed_at:
            cooldown_remaining_seconds = max(
                0, int((cooldown_until - observed_at).total_seconds())
            )
    return {
        "current_losing_streak": portfolio_state.consecutive_losses,
        "cooldown_active": "CONSECUTIVE_LOSS_COOLDOWN_ACTIVE" in risk_reasons,
        "cooldown_until": cooldown_until.isoformat() if cooldown_until is not None else None,
        "cooldown_remaining_seconds": cooldown_remaining_seconds,
        "last_successful_settlement_at": (
            last_successful_settlement_at.isoformat()
            if last_successful_settlement_at is not None
            else None
        ),
        "risk_reasons": list(risk_reasons),
    }


def _payload_decimal(payload: Mapping[str, object], primary: str, fallback: str) -> Decimal:
    return Decimal(str(payload.get(primary, payload.get(fallback, "0"))))


@dataclass(frozen=True, slots=True)
class _PaperCapitalGate:
    status: str
    raw_available_decimal: Decimal | None
    spendable_decimal: Decimal

    @property
    def raw_available_capital(self) -> str | None:
        if self.raw_available_decimal is None:
            return None
        return str(self.raw_available_decimal)

    @property
    def spendable_capital(self) -> str:
        return str(self.spendable_decimal)


def _paper_capital_gate(
    paper_summary: Mapping[str, object],
    required_capital: Decimal,
    *,
    raw_available_key: str = "raw_available_capital",
) -> _PaperCapitalGate:
    try:
        raw_value = paper_summary.get(raw_available_key)
        if raw_value is None and raw_available_key != "raw_available_capital":
            raw_value = paper_summary.get("raw_available_capital")
        if raw_value is None:
            raw_value = paper_summary.get("available_capital")
        if raw_value is None:
            raise ValueError("raw_available_capital missing")
        raw_available = Decimal(str(raw_value))
    except Exception:
        return _PaperCapitalGate("PAPER_CAPITAL_STATE_INVALID", None, Decimal("0"))
    if not raw_available.is_finite():
        return _PaperCapitalGate("PAPER_CAPITAL_STATE_INVALID", None, Decimal("0"))
    if raw_available < Decimal("0"):
        return _PaperCapitalGate("PAPER_CAPITAL_DEFICIT", raw_available, Decimal("0"))
    if raw_available <= Decimal("0") or raw_available < required_capital:
        return _PaperCapitalGate(
            "INSUFFICIENT_PAPER_CAPITAL",
            raw_available,
            max(Decimal("0"), raw_available),
        )
    return _PaperCapitalGate("PAPER_CAPITAL_OK", raw_available, raw_available)


def _apply_paper_directional_reduced_stake(
    candidate: StrategyCandidate,
    pricing: DepthSimulation,
    brake: "_PaperDirectionalEntryBrake",
) -> tuple[StrategyCandidate, Decimal, Decimal, dict[str, object]]:
    if (
        not brake.stake_reduced
        or pricing.all_in_cost_per_share is None
        or pricing.vwap is None
        or pricing.filled_quantity <= Decimal("0")
        or candidate.required_capital <= brake.reduced_stake_cap
    ):
        return candidate, pricing.filled_quantity, pricing.total_fee_usdc, brake.payload()
    capped_capital = min(candidate.required_capital, brake.reduced_stake_cap)
    execution_quantity = capped_capital / pricing.all_in_cost_per_share
    fee_ratio = execution_quantity / pricing.filled_quantity
    execution_fee = pricing.total_fee_usdc * fee_ratio
    expected_net_value = (
        candidate.expected_net_value * execution_quantity / pricing.filled_quantity
    )
    reduced_candidate = replace(
        candidate,
        required_capital=capped_capital,
        expected_net_value=expected_net_value,
    )
    payload = {
        **brake.payload(),
        "original_required_capital": str(candidate.required_capital),
        "effective_required_capital": str(capped_capital),
        "original_shares": str(pricing.filled_quantity),
        "effective_shares": str(execution_quantity),
        "original_fee": str(pricing.total_fee_usdc),
        "effective_fee": str(execution_fee),
    }
    return reduced_candidate, execution_quantity, execution_fee, payload


@dataclass(frozen=True, slots=True)
class _PaperDirectionalEntryBrake:
    reasons: tuple[str, ...]
    observation_reasons: tuple[str, ...]
    initial_equity: Decimal | None
    paper_current_equity: Decimal | None
    open_cost_basis: Decimal | None
    global_open_cost_basis: Decimal | None
    structural_open_cost_basis: Decimal | None
    directional_available_capital: Decimal | None
    open_trade_count: int | None
    global_open_trade_count: int | None
    structural_open_trade_count: int | None
    same_asset_open_count: int
    recent_settled_count: int
    recent_win_rate: Decimal | None
    recent_realized_pnl: Decimal
    baseline_stake_cap: Decimal
    reduced_stake_cap: Decimal

    @property
    def active(self) -> bool:
        return bool(self.reasons)

    @property
    def stake_reduced(self) -> bool:
        return any(
            reason
            in {
                "PAPER_DRAWDOWN_BRAKE_ACTIVE",
                "POOR_RECENT_PAPER_PERFORMANCE",
                "BASELINE_RESEARCH_STAKE_CAP",
            }
            for reason in self.observation_reasons
        )

    @property
    def stake_reduction_reason(self) -> str | None:
        if not self.stake_reduced:
            return None
        return self.observation_reasons[0]

    @property
    def reason(self) -> str:
        if not self.reasons:
            return "PAPER_RISK_BRAKE_CLEAR"
        return self.reasons[0]

    def payload(self) -> dict[str, object]:
        return {
            "risk_brake_active": self.active,
            "risk_brake_reason": self.reason if self.active else None,
            "risk_reasons": list(self.reasons),
            "risk_observation_reasons": list(self.observation_reasons),
            "risk_stake_reduced": self.stake_reduced,
            "risk_stake_reduction_reason": self.stake_reduction_reason,
            "initial_equity": str(self.initial_equity)
            if self.initial_equity is not None
            else None,
            "paper_current_equity": str(self.paper_current_equity)
            if self.paper_current_equity is not None
            else None,
            "open_cost_basis": str(self.open_cost_basis)
            if self.open_cost_basis is not None
            else None,
            "directional_open_cost_basis": str(self.open_cost_basis)
            if self.open_cost_basis is not None
            else None,
            "global_open_cost_basis": str(self.global_open_cost_basis)
            if self.global_open_cost_basis is not None
            else None,
            "structural_open_cost_basis": str(self.structural_open_cost_basis)
            if self.structural_open_cost_basis is not None
            else None,
            "directional_available_capital": str(self.directional_available_capital)
            if self.directional_available_capital is not None
            else None,
            "open_trade_count": self.open_trade_count,
            "directional_open_trade_count": self.open_trade_count,
            "global_open_trade_count": self.global_open_trade_count,
            "structural_open_trade_count": self.structural_open_trade_count,
            "same_asset_open_count": self.same_asset_open_count,
            "recent_directional_settled_count": self.recent_settled_count,
            "recent_directional_win_rate": str(self.recent_win_rate)
            if self.recent_win_rate is not None
            else None,
            "recent_directional_pnl": str(self.recent_realized_pnl),
            "baseline_stake_cap_usdc": str(self.baseline_stake_cap),
            "reduced_stake_cap_usdc": str(self.reduced_stake_cap),
        }


def _paper_directional_entry_brake(
    paper_summary: Mapping[str, object],
    *,
    open_trades: Sequence[object],
    recent_trades: Sequence[object],
    candidate: StrategyCandidate,
    market: Market,
    forecast: ProbabilityForecast | None,
) -> _PaperDirectionalEntryBrake:
    initial_equity = _safe_decimal(paper_summary.get("initial_equity"))
    paper_current_equity = _safe_decimal(
        paper_summary.get("directional_current_equity")
        if paper_summary.get("directional_current_equity") is not None
        else paper_summary.get("paper_current_equity")
    )
    open_cost_basis = _safe_decimal(
        paper_summary.get("directional_open_cost_basis")
        if paper_summary.get("directional_open_cost_basis") is not None
        else paper_summary.get("open_cost_basis")
    )
    global_open_cost_basis = _safe_decimal(paper_summary.get("open_cost_basis"))
    structural_open_cost_basis = _safe_decimal(
        paper_summary.get("structural_open_cost_basis")
    )
    directional_available_capital = _safe_decimal(
        paper_summary.get("directional_raw_available_capital")
    )
    open_trade_count = len(open_trades)
    global_open_trade_count = _safe_int(paper_summary.get("open_trade_count"))
    structural_open_trade_count = _safe_int(
        paper_summary.get("structural_open_trade_count")
    )
    same_asset_open_count = sum(
        1 for item in open_trades if str(getattr(item, "asset", "")) == market.asset.value
    )
    recent_settled = tuple(
        item
        for item in recent_trades
        if str(getattr(item, "status", "")).upper() == "SETTLED"
    )[:_PAPER_RECENT_PERFORMANCE_LIMIT]
    recent_wins = sum(1 for item in recent_settled if _trade_win_loss(item) == "WIN")
    recent_realized_pnl = sum(
        (_trade_realized_pnl(item) for item in recent_settled), Decimal("0")
    )
    recent_win_rate = (
        Decimal(recent_wins) / Decimal(len(recent_settled)) if recent_settled else None
    )
    reasons: list[str] = []
    observation_reasons: list[str] = []
    if initial_equity is None or paper_current_equity is None or open_cost_basis is None:
        reasons.append("PAPER_CAPITAL_STATE_INVALID")
    else:
        if paper_current_equity <= initial_equity * (
            Decimal("1") - _PAPER_DRAWDOWN_BRAKE_RATIO
        ):
            observation_reasons.append("PAPER_DRAWDOWN_BRAKE_ACTIVE")
        if (
            paper_current_equity > Decimal("0")
            and open_cost_basis >= paper_current_equity * _PAPER_MAX_OPEN_EXPOSURE_RATIO
        ):
            reasons.append("OPEN_EXPOSURE_LIMIT")
    if (
        open_trade_count is not None
        and open_trade_count >= _PAPER_MAX_OPEN_DIRECTIONAL_POSITIONS
    ):
        reasons.append("MAXIMUM_PAPER_POSITIONS")
    if same_asset_open_count >= _PAPER_MAX_OPEN_DIRECTIONAL_POSITIONS_PER_ASSET:
        reasons.append("OVERLAPPING_ASSET_LIMIT")
    if (
        len(recent_settled) >= _PAPER_RECENT_PERFORMANCE_SAMPLE
        and (
            (recent_win_rate is not None and recent_win_rate < _PAPER_RECENT_MIN_WIN_RATE)
            or recent_realized_pnl <= _PAPER_RECENT_MAX_LOSS_USDC
        )
    ):
        observation_reasons.append("POOR_RECENT_PAPER_PERFORMANCE")
    if (
        forecast is not None
        and forecast.model_version == PAPER_RESEARCH_BASELINE_MODEL_VERSION
        and candidate.required_capital > _PAPER_BASELINE_MAX_STAKE_USDC
    ):
        observation_reasons.append("BASELINE_RESEARCH_STAKE_CAP")
    return _PaperDirectionalEntryBrake(
        tuple(dict.fromkeys(reasons)),
        tuple(dict.fromkeys(observation_reasons)),
        initial_equity,
        paper_current_equity,
        open_cost_basis,
        global_open_cost_basis,
        structural_open_cost_basis,
        directional_available_capital,
        open_trade_count,
        global_open_trade_count,
        structural_open_trade_count,
        same_asset_open_count,
        len(recent_settled),
        recent_win_rate,
        recent_realized_pnl,
        _PAPER_BASELINE_MAX_STAKE_USDC,
        _PAPER_POOR_PERFORMANCE_REDUCED_STAKE_USDC,
    )


def _safe_decimal(value: object) -> Decimal | None:
    try:
        parsed = Decimal(str(value))
    except Exception:
        return None
    if not parsed.is_finite():
        return None
    return parsed


def _safe_int(value: object) -> int | None:
    try:
        return int(str(value))
    except Exception:
        return None


def _trade_win_loss(item: object) -> str | None:
    payload = getattr(item, "payload", {})
    if not isinstance(payload, Mapping):
        return None
    value = payload.get("win_loss")
    return str(value).upper() if value is not None else None


def _trade_realized_pnl(item: object) -> Decimal:
    payload = getattr(item, "payload", {})
    if not isinstance(payload, Mapping):
        return Decimal("0")
    return _safe_decimal(payload.get("realized_paper_pnl")) or Decimal("0")


def _slug(bucket: MarketBucket, start: datetime) -> str:
    if bucket.horizon is not Horizon.ONE_HOUR:
        return epoch_slug(window_containing(bucket, start))
    try:
        eastern = start.astimezone(ZoneInfo("America/New_York"))
    except ZoneInfoNotFoundError:
        eastern = start.astimezone(timezone(timedelta(hours=-4), "America/New_York"))
    hour = eastern.hour % 12 or 12
    meridiem = "am" if eastern.hour < 12 else "pm"
    return (
        f"{_ASSET_NAME[bucket.asset]}-up-or-down-{_MONTH_NAME[eastern.month]}-"
        f"{eastern.day}-{eastern.year}-{hour}{meridiem}-et"
    )


def _object(value: object, name: str) -> Mapping[str, object]:
    if not isinstance(value, Mapping):
        raise MarketDataSchemaError(f"{name} was not an object")
    return value


def _sequence(value: object, name: str) -> Sequence[object]:
    if isinstance(value, (str, bytes)) or not isinstance(value, Sequence):
        raise MarketDataSchemaError(f"{name} was not an array")
    return value


def _text(value: object, name: str) -> str:
    if not isinstance(value, str) or not value or value != value.strip():
        raise MarketDataSchemaError(f"{name} was not a non-empty string")
    return value


def _integer(value: object, name: str) -> int:
    if isinstance(value, bool):
        raise MarketDataSchemaError(f"{name} was not an integer")
    try:
        return int(str(value))
    except (TypeError, ValueError) as exc:
        raise MarketDataSchemaError(f"{name} was not an integer") from exc


def _git_commit() -> str:
    completed = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    )
    return completed.stdout.strip()


if __name__ == "__main__":
    main()
