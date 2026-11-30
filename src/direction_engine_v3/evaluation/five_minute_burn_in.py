"""Stage 5 four-asset 5m burn-in validation, observability, and Go/No-Go engine.

Strictly read-only across directional_corpus.sqlite3, paper.sqlite3,
*_5m_v2_artifact.json, and promotions.json. Never mutates state, promotes
models, or enables LIVE execution (real_order_submission is always False).
"""

from __future__ import annotations

import json
import math
import sqlite3
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Final

from direction_engine_v3.config import APP_MODE, LIVE_AUTO_ARM, LIVE_TRADING_ENABLED
from direction_engine_v3.domain import Asset, Horizon
from direction_engine_v3.features import DIRECTIONAL_FEATURE_SCHEMA_V2
from direction_engine_v3.market_data import MarketBucket
from direction_engine_v3.models import (
    FiveMinRuntimeArtifact,
    ModelGovernanceDecision,
    discover_5m_artifacts,
    load_paper_registry_from_corpus,
    load_promoted_models,
)
from direction_engine_v3.storage.directional_corpus import CHECKPOINT_TARGETS_SECONDS_V2

FIVE_MIN_BURN_IN_SCHEMA_VERSION: Final = "FIVE_MIN_BURN_IN_REPORT_V1"
_NEAR_ZERO: Final = 1e-12


@dataclass(frozen=True, slots=True)
class FiveMinBurnInPolicy:
    minimum_labeled_conditions: int = 30
    minimum_pricing_coverage: float = 0.80
    minimum_burn_in_trades: int = 20
    maximum_drawdown_usdc: float = 6.0
    maximum_realized_brier: float = 0.25
    minimum_burn_in_unique_conditions: int | None = None

    def __post_init__(self) -> None:
        if self.minimum_labeled_conditions < 1:
            raise ValueError("minimum_labeled_conditions must be positive")
        if not (0.0 <= self.minimum_pricing_coverage <= 1.0):
            raise ValueError("minimum_pricing_coverage must be in [0, 1]")
        if self.minimum_burn_in_trades < 1:
            raise ValueError("minimum_burn_in_trades must be positive")
        if (
            self.minimum_burn_in_unique_conditions is not None
            and self.minimum_burn_in_unique_conditions < 1
        ):
            raise ValueError("minimum_burn_in_unique_conditions must be positive")
        if self.maximum_drawdown_usdc <= 0.0:
            raise ValueError("maximum_drawdown_usdc must be positive")
        if not (0.0 < self.maximum_realized_brier <= 1.0):
            raise ValueError("maximum_realized_brier must be in (0, 1]")

    @property
    def effective_minimum_burn_in_unique_conditions(self) -> int:
        return (
            self.minimum_burn_in_trades
            if self.minimum_burn_in_unique_conditions is None
            else self.minimum_burn_in_unique_conditions
        )


@dataclass(frozen=True, slots=True)
class FiveMinBurnInAssetReport:
    asset: Asset
    verdict: str  # "GO_PAPER_CANDIDATE" | "INSUFFICIENT_EVIDENCE" | "NO_GO"
    # Data & pricing coverage
    v2_row_count: int
    unique_conditions: int
    labeled_unique_conditions: int
    pricing_coverage: float
    checkpoint_counts: dict[str, int]
    # Offline v2 artifact & CLOB skill
    artifact_status: str  # "READY" | "MISSING" | "REJECTED"
    artifact_error: str | None
    model_id: str | None
    model_family: str | None
    selected_checkpoint: int | None
    artifact_checksum: str | None
    offline_go_verdict: str | None
    winner_brier: float | None
    clob_brier: float | None
    brier_skill_vs_clob: float | None
    logloss_delta_vs_clob: float | None
    offline_realized_ev: float | None
    # Promotion & governance
    governance_state: str
    execution_permission: str
    promotion_id: str | None
    paper_execution_allowed: bool
    promotion_reason: str
    # Live burn-in paper trade performance (strictly attributed to current artifact/promotion)
    settled_trade_count: int
    open_trade_count: int
    win_count: int
    loss_count: int
    win_rate: float | None
    underdog_trade_count: int
    underdog_win_rate: float | None
    underdog_realized_pnl: float
    realized_pnl_usdc: float
    total_staked_usdc: float
    roi: float | None
    mean_kelly_applied_fraction: float | None
    max_drawdown_usdc: float
    profit_factor: float | None
    realized_brier: float | None
    realized_log_loss: float | None
    top_abstain_reasons: tuple[tuple[str, int], ...]
    # Gates
    gate_table: tuple[dict[str, str], ...]
    failed_gates: tuple[str, ...]
    # F03/F04 attribution, independent condition count, run scope & probability coverage
    excluded_trade_count: int = 0
    excluded_trade_reasons: dict[str, int] | None = None
    probability_sample_count: int = 0
    settled_unique_condition_count: int = 0
    evaluated_paper_run_ids: tuple[str, ...] = ()
    mixed_paper_runs: bool = False

    def as_dict(self) -> dict[str, object]:
        return {
            "asset": self.asset.value,
            "horizon": Horizon.FIVE_MINUTES.value,
            "verdict": self.verdict,
            "data": {
                "v2_row_count": self.v2_row_count,
                "unique_conditions": self.unique_conditions,
                "labeled_unique_conditions": self.labeled_unique_conditions,
                "pricing_coverage": self.pricing_coverage,
                "checkpoint_counts": dict(self.checkpoint_counts),
            },
            "artifact": {
                "status": self.artifact_status,
                "error": self.artifact_error,
                "model_id": self.model_id,
                "model_family": self.model_family,
                "selected_checkpoint": self.selected_checkpoint,
                "artifact_checksum": self.artifact_checksum,
                "offline_go_verdict": self.offline_go_verdict,
                "winner_brier": self.winner_brier,
                "clob_brier": self.clob_brier,
                "brier_skill_vs_clob": self.brier_skill_vs_clob,
                "logloss_delta_vs_clob": self.logloss_delta_vs_clob,
                "offline_realized_ev": self.offline_realized_ev,
            },
            "governance": {
                "state": self.governance_state,
                "execution_permission": self.execution_permission,
                "promotion_id": self.promotion_id,
                "paper_execution_allowed": self.paper_execution_allowed,
                "reason": self.promotion_reason,
            },
            "burn_in": {
                "settled_trade_count": self.settled_trade_count,
                "settled_unique_condition_count": self.settled_unique_condition_count,
                "open_trade_count": self.open_trade_count,
                "excluded_trade_count": self.excluded_trade_count,
                "excluded_trade_reasons": dict(self.excluded_trade_reasons or {}),
                "evaluated_paper_run_ids": list(self.evaluated_paper_run_ids),
                "mixed_paper_runs": self.mixed_paper_runs,
                "probability_sample_count": self.probability_sample_count,
                "win_count": self.win_count,
                "loss_count": self.loss_count,
                "win_rate": self.win_rate,
                "underdog_trade_count": self.underdog_trade_count,
                "underdog_win_rate": self.underdog_win_rate,
                "underdog_realized_pnl": self.underdog_realized_pnl,
                "realized_pnl_usdc": self.realized_pnl_usdc,
                "total_staked_usdc": self.total_staked_usdc,
                "roi": self.roi,
                "mean_kelly_applied_fraction": self.mean_kelly_applied_fraction,
                "max_drawdown_usdc": self.max_drawdown_usdc,
                "profit_factor": self.profit_factor,
                "realized_brier": self.realized_brier,
                "realized_log_loss": self.realized_log_loss,
                "top_abstain_reasons": [
                    {"reason": reason, "count": count}
                    for reason, count in self.top_abstain_reasons
                ],
            },
            "gate_table": list(self.gate_table),
            "failed_gates": list(self.failed_gates),
            "real_order_submission": False,
        }


@dataclass(frozen=True, slots=True)
class FiveMinBurnInReport:
    schema_version: str
    generated_at: datetime
    overall_verdict: str
    ready_assets: tuple[str, ...]
    accumulating_assets: tuple[str, ...]
    no_go_assets: tuple[str, ...]
    assets: dict[str, FiveMinBurnInAssetReport]
    policy: FiveMinBurnInPolicy
    insufficient_evidence_assets: tuple[str, ...] = ()
    evaluated_paper_run_ids: tuple[str, ...] = ()
    mixed_paper_runs: bool = False

    def as_dict(self) -> dict[str, object]:
        return {
            "schema_version": self.schema_version,
            "generated_at": self.generated_at.isoformat(),
            "app_mode": APP_MODE,
            "live_trading_enabled": LIVE_TRADING_ENABLED,
            "live_auto_arm": LIVE_AUTO_ARM,
            "real_order_submission": False,
            "overall_verdict": self.overall_verdict,
            "ready_assets": list(self.ready_assets),
            "insufficient_evidence_assets": list(self.insufficient_evidence_assets),
            "accumulating_assets": list(self.accumulating_assets),
            "no_go_assets": list(self.no_go_assets),
            "evaluated_paper_run_ids": list(self.evaluated_paper_run_ids),
            "mixed_paper_runs": self.mixed_paper_runs,
            "policy": {
                "minimum_labeled_conditions": self.policy.minimum_labeled_conditions,
                "minimum_pricing_coverage": self.policy.minimum_pricing_coverage,
                "minimum_burn_in_trades": self.policy.minimum_burn_in_trades,
                "minimum_burn_in_unique_conditions": (
                    self.policy.effective_minimum_burn_in_unique_conditions
                ),
                "maximum_drawdown_usdc": self.policy.maximum_drawdown_usdc,
                "maximum_realized_brier": self.policy.maximum_realized_brier,
            },
            "assets": {key: value.as_dict() for key, value in self.assets.items()},
        }


def run_5m_burn_in_audit(
    *,
    data_dir: Path,
    artifact_dir: Path,
    promotion_store_path: Path | None = None,
    policy: FiveMinBurnInPolicy | None = None,
    now: datetime | None = None,
) -> FiveMinBurnInReport:
    """Audit all four 5m crypto buckets end-to-end in strict read-only mode."""

    active_policy = policy or FiveMinBurnInPolicy()
    generated_at = now or datetime.now(UTC)
    corpus_path = data_dir / "directional_corpus.sqlite3"
    paper_path = data_dir / "paper.sqlite3"
    promo_path = (
        promotion_store_path
        if promotion_store_path is not None
        else artifact_dir / "promotions.json"
    )

    loaded_v2, rejected_v2 = discover_5m_artifacts(artifact_dir)
    registry_result = load_paper_registry_from_corpus(None, artifact_dir=artifact_dir)
    promoted_models = load_promoted_models(promo_path, registry=registry_result.registry)

    corpus_stats = _read_corpus_5m_stats(corpus_path)
    paper_rows_by_asset, abstains_by_asset = _read_paper_5m_rows(paper_path)

    asset_reports: dict[str, FiveMinBurnInAssetReport] = {}
    ready: list[str] = []
    insufficient: list[str] = []
    no_go: list[str] = []

    for asset in Asset:
        bucket = MarketBucket(asset, Horizon.FIVE_MINUTES)
        v2_artifact = loaded_v2.get(bucket)
        promo_decision = _resolve_bucket_promotion(bucket, v2_artifact, promoted_models)
        paper_stats = _aggregate_attributed_paper_stats(
            rows=paper_rows_by_asset[asset.value],
            abstains=abstains_by_asset[asset.value],
            v2_artifact=v2_artifact,
            promo_decision=promo_decision,
            report_now=generated_at,
        )
        report = _audit_single_asset(
            asset=asset,
            bucket=bucket,
            corpus=corpus_stats[asset.value],
            paper=paper_stats,
            v2_artifact=v2_artifact,
            v2_rejection=rejected_v2.get(bucket),
            promo_decision=promo_decision,
            policy=active_policy,
        )
        asset_reports[asset.value] = report
        if report.verdict == "GO_PAPER_CANDIDATE":
            ready.append(asset.value)
        elif report.verdict == "NO_GO":
            no_go.append(asset.value)
        else:
            insufficient.append(asset.value)

    if ready and not no_go and not insufficient:
        overall = "GO_PAPER_CANDIDATE"
    elif ready:
        overall = "PARTIAL_GO_PAPER_CANDIDATE"
    elif no_go and not insufficient:
        overall = "NO_GO"
    elif no_go:
        overall = "MIXED_NO_GO_AND_INSUFFICIENT_EVIDENCE"
    else:
        overall = "INSUFFICIENT_EVIDENCE"

    all_run_ids: set[str] = set()
    for item in asset_reports.values():
        all_run_ids.update(item.evaluated_paper_run_ids)
    sorted_all_runs = tuple(sorted(all_run_ids))

    return FiveMinBurnInReport(
        schema_version=FIVE_MIN_BURN_IN_SCHEMA_VERSION,
        generated_at=generated_at,
        overall_verdict=overall,
        ready_assets=tuple(ready),
        accumulating_assets=tuple(insufficient),
        no_go_assets=tuple(no_go),
        assets=asset_reports,
        policy=active_policy,
        insufficient_evidence_assets=tuple(insufficient),
        evaluated_paper_run_ids=sorted_all_runs,
        mixed_paper_runs=len(sorted_all_runs) > 1,
    )


def render_5m_burn_in_markdown(report: FiveMinBurnInReport) -> str:
    lines = [
        "# 4-Asset 5m Burn-In & Go/No-Go Report",
        "",
        f"- Generated At: `{report.generated_at.isoformat()}`",
        f"- Overall Verdict: **{report.overall_verdict}**",
        f"- Ready (`GO_PAPER_CANDIDATE`): `{list(report.ready_assets)}`",
        f"- Insufficient Evidence: `{list(report.insufficient_evidence_assets)}`",
        f"- No-Go: `{list(report.no_go_assets)}`",
        f"- Evaluated Paper Run Scope: `{list(report.evaluated_paper_run_ids)}` "
        f"(mixed_runs=`{report.mixed_paper_runs}`)",
        f"- Safety: `APP_MODE={APP_MODE}`, `LIVE_TRADING_ENABLED={LIVE_TRADING_ENABLED}`, "
        f"`real_order_submission=False`",
        "",
        "## 4-Asset 5m Summary Matrix",
        "",
        "| Asset | Verdict | Labeled | Pricing Cov | Artifact | Skill vs CLOB | "
        "Permission | Settled Trades / Uniq Cond (Excl) | WinRate | Underdogs | Mean Kelly | "
        "PnL (USDC) | ROI | MaxDD | Realized Brier |",
        "|---|---|---:|---:|---|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for asset in Asset:
        item = report.assets[asset.value]
        lines.append(
            f"| {item.asset.value} | **{item.verdict}** | {item.labeled_unique_conditions} | "
            f"{item.pricing_coverage:.1%} | {item.artifact_status} "
            f"({item.offline_go_verdict or 'NA'}) | {_fmt_opt(item.brier_skill_vs_clob)} | "
            f"{item.execution_permission} | "
            f"{item.settled_trade_count} / {item.settled_unique_condition_count} "
            f"({item.excluded_trade_count}) | "
            f"{_fmt_pct(item.win_rate)} | {item.underdog_trade_count} | "
            f"{_fmt_opt(item.mean_kelly_applied_fraction)} | {item.realized_pnl_usdc:+.4f} | "
            f"{_fmt_pct(item.roi)} | {item.max_drawdown_usdc:.4f} | "
            f"{_fmt_opt(item.realized_brier)} |"
        )
    for asset in Asset:
        item = report.assets[asset.value]
        lines.extend(
            [
                "",
                f"## {item.asset.value}-5m Gates & Diagnostics",
                "",
                f"- Model ID: `{item.model_id}` | Family: `{item.model_family}` | "
                f"Checksum: `{item.artifact_checksum}`",
                f"- Governance: `{item.governance_state}` / `{item.execution_permission}` "
                f"(`{item.promotion_reason}`)",
                f"- Run Scope: `{list(item.evaluated_paper_run_ids)}` "
                f"(mixed_runs=`{item.mixed_paper_runs}`) | "
                f"Independent Settled Conditions: `{item.settled_unique_condition_count}` "
                f"(trades=`{item.settled_trade_count}`)",
                f"- Excluded Trades: `{item.excluded_trade_count}` "
                f"({dict(item.excluded_trade_reasons or {})})",
                f"- Underdog Trades: `{item.underdog_trade_count}` | "
                f"WinRate: `{_fmt_pct(item.underdog_win_rate)}` | "
                f"Underdog PnL: `{item.underdog_realized_pnl:+.4f} USDC`",
                "",
                "| Gate | Result | Evidence |",
                "|---|---|---|",
            ]
        )
        for gate in item.gate_table:
            lines.append(f"| {gate['gate']} | {gate['result']} | {gate['evidence']} |")
        if item.top_abstain_reasons:
            reasons_str = ", ".join(f"`{r}` ({c})" for r, c in item.top_abstain_reasons)
            lines.append(f"\n- Top Abstains: {reasons_str}")
    return "\n".join(lines) + "\n"


def _resolve_bucket_promotion(
    bucket: MarketBucket,
    v2_artifact: FiveMinRuntimeArtifact | None,
    promoted_models: dict[tuple[MarketBucket, str], ModelGovernanceDecision],
) -> ModelGovernanceDecision | None:
    if v2_artifact is not None:
        direct = promoted_models.get((bucket, v2_artifact.model_id))
        if direct is not None:
            return direct
    for (p_bucket, _), decision in promoted_models.items():
        if p_bucket == bucket:
            return decision
    return None


def _audit_single_asset(
    *,
    asset: Asset,
    bucket: MarketBucket,
    corpus: dict[str, object],
    paper: dict[str, object],
    v2_artifact: FiveMinRuntimeArtifact | None,
    v2_rejection: str | None,
    promo_decision: ModelGovernanceDecision | None,
    policy: FiveMinBurnInPolicy,
) -> FiveMinBurnInAssetReport:
    del bucket
    # 1. Artifact + offline 3-way benchmark extraction
    if v2_rejection is not None:
        artifact_status = "REJECTED"
        artifact_error: str | None = v2_rejection
    elif v2_artifact is not None:
        artifact_status = "READY"
        artifact_error = None
    else:
        artifact_status = "MISSING"
        artifact_error = None

    bench = _read_artifact_benchmarks(v2_artifact) if v2_artifact is not None else {}

    # 2. Promotion / governance resolution
    if promo_decision is not None:
        gov_state = promo_decision.state.value
        exec_perm = promo_decision.execution_permission.value
        promo_id = promo_decision.promotion_id
        paper_allowed = promo_decision.paper_execution_allowed
        promo_reason = promo_decision.reason
    elif v2_artifact is not None:
        gov_state = "SHADOW_CANDIDATE"
        exec_perm = "NONE"
        promo_id = None
        paper_allowed = False
        promo_reason = "MODEL_NOT_PROMOTED"
    else:
        gov_state = "SHADOW_ONLY"
        exec_perm = "NONE"
        promo_id = None
        paper_allowed = False
        promo_reason = "V2_ARTIFACT_MISSING"

    # 3. Extract corpus & attributed paper metrics
    v2_rows = int(str(corpus["v2_row_count"]))
    unique_cond = int(str(corpus["unique_conditions"]))
    labeled_cond = int(str(corpus["labeled_unique_conditions"]))
    pricing_cov = float(str(corpus["pricing_coverage"]))
    cp_counts_obj = corpus["checkpoint_counts"]
    cp_counts = dict(cp_counts_obj) if isinstance(cp_counts_obj, dict) else {}

    settled_count = int(str(paper["settled_trade_count"]))
    settled_unique_cond_count = int(str(paper["settled_unique_condition_count"]))
    open_count = int(str(paper["open_trade_count"]))
    excluded_count = int(str(paper["excluded_trade_count"]))
    excluded_reasons_raw = paper["excluded_trade_reasons"]
    excluded_reasons = dict(excluded_reasons_raw) if isinstance(excluded_reasons_raw, dict) else {}
    run_ids_raw = paper["evaluated_paper_run_ids"]
    evaluated_run_ids = (
        tuple(str(item) for item in run_ids_raw)
        if isinstance(run_ids_raw, (list, tuple))
        else ()
    )
    mixed_runs = bool(paper["mixed_paper_runs"])
    prob_sample_count = int(str(paper["probability_sample_count"]))
    win_count = int(str(paper["win_count"]))
    loss_count = int(str(paper["loss_count"]))
    win_rate = _opt_float(paper["win_rate"])
    underdog_count = int(str(paper["underdog_trade_count"]))
    underdog_wr = _opt_float(paper["underdog_win_rate"])
    underdog_pnl = float(str(paper["underdog_realized_pnl"]))
    realized_pnl = float(str(paper["realized_pnl_usdc"]))
    total_staked = float(str(paper["total_staked_usdc"]))
    roi = _opt_float(paper["roi"])
    mean_kelly = _opt_float(paper["mean_kelly_applied_fraction"])
    max_dd = float(str(paper["max_drawdown_usdc"]))
    bucket_max_dd = float(str(paper["bucket_max_drawdown_usdc"]))
    pf = _opt_float(paper["profit_factor"])
    realized_brier = _opt_float(paper["realized_brier"])
    realized_ll = _opt_float(paper["realized_log_loss"])
    abstains_raw = paper["top_abstain_reasons"]
    top_abstains = tuple(abstains_raw) if isinstance(abstains_raw, list) else ()

    # 4. Evaluate 6 Go/No-Go gates fail-closed (F04: missing evidence -> INSUFFICIENT_EVIDENCE)
    failed: list[str] = []
    hard_no_go: list[str] = []
    insufficient_codes: list[str] = []

    if labeled_cond < policy.minimum_labeled_conditions:
        failed.append("DATA_LABELED_CONDITIONS_INSUFFICIENT")
        insufficient_codes.append("DATA_LABELED_CONDITIONS_INSUFFICIENT")
    if pricing_cov < policy.minimum_pricing_coverage:
        failed.append("DATA_PRICING_COVERAGE_INSUFFICIENT")
        insufficient_codes.append("DATA_PRICING_COVERAGE_INSUFFICIENT")

    brier_skill = _opt_float(bench.get("brier_skill_vs_clob"))
    ll_delta = _opt_float(bench.get("logloss_delta_vs_clob"))
    clob_brier = _opt_float(bench.get("clob_brier"))
    matched_clob_count = _opt_int(bench.get("matched_clob_count"))
    offline_clob_cov = _opt_float(bench.get("clob_coverage"))
    beats_clob = (brier_skill is not None and brier_skill > 0.0) or (
        ll_delta is not None and ll_delta < 0.0
    )
    if artifact_status == "REJECTED":
        failed.append("V2_ARTIFACT_TAMPERED_OR_INVALID")
        hard_no_go.append("V2_ARTIFACT_TAMPERED_OR_INVALID")
    elif v2_artifact is None:
        failed.append("V2_ARTIFACT_MISSING")
        insufficient_codes.append("V2_ARTIFACT_MISSING")
    elif v2_artifact.go_verdict != "GO":
        failed.append("V2_ARTIFACT_NOT_GO")
        hard_no_go.append("V2_ARTIFACT_NOT_GO")
    elif clob_brier is None or (brier_skill is None and ll_delta is None):
        failed.append("V2_ARTIFACT_CLOB_BENCHMARK_MISSING")
        insufficient_codes.append("V2_ARTIFACT_CLOB_BENCHMARK_MISSING")
    elif (
        matched_clob_count is None
        or matched_clob_count <= 0
        or offline_clob_cov is None
        or offline_clob_cov < 0.30
        or offline_clob_cov > 1.0
    ):
        failed.append("V2_ARTIFACT_CLOB_COVERAGE_INSUFFICIENT")
        insufficient_codes.append("V2_ARTIFACT_CLOB_COVERAGE_INSUFFICIENT")
    elif not beats_clob:
        failed.append("V2_ARTIFACT_DOES_NOT_BEAT_CLOB")
        hard_no_go.append("V2_ARTIFACT_DOES_NOT_BEAT_CLOB")

    if gov_state == "QUARANTINED":
        failed.append("PROMOTION_QUARANTINED")
        hard_no_go.append("PROMOTION_QUARANTINED")
    elif not paper_allowed:
        failed.append("MODEL_NOT_PROMOTED_FOR_PAPER")
        insufficient_codes.append("MODEL_NOT_PROMOTED_FOR_PAPER")

    min_unique_conds = policy.effective_minimum_burn_in_unique_conditions
    sample_insufficient = False
    if settled_count < policy.minimum_burn_in_trades:
        failed.append("BURN_IN_SETTLED_SAMPLE_INSUFFICIENT")
        insufficient_codes.append("BURN_IN_SETTLED_SAMPLE_INSUFFICIENT")
        sample_insufficient = True
    if settled_unique_cond_count < min_unique_conds:
        failed.append("BURN_IN_UNIQUE_CONDITIONS_INSUFFICIENT")
        insufficient_codes.append("BURN_IN_UNIQUE_CONDITIONS_INSUFFICIENT")
        sample_insufficient = True

    if sample_insufficient:
        if settled_count == 0 or realized_brier is None or prob_sample_count < settled_count:
            failed.append("BURN_IN_PROBABILITY_EVIDENCE_MISSING")
            insufficient_codes.append("BURN_IN_PROBABILITY_EVIDENCE_MISSING")
    else:
        if realized_pnl <= 0.0:
            failed.append("BURN_IN_EXPECTANCY_NOT_POSITIVE")
            hard_no_go.append("BURN_IN_EXPECTANCY_NOT_POSITIVE")
        if realized_brier is None or prob_sample_count < settled_count:
            failed.append("BURN_IN_PROBABILITY_EVIDENCE_MISSING")
            insufficient_codes.append("BURN_IN_PROBABILITY_EVIDENCE_MISSING")
        elif realized_brier >= policy.maximum_realized_brier:
            failed.append("BURN_IN_BRIER_NOT_BETTER_THAN_RANDOM")
            hard_no_go.append("BURN_IN_BRIER_NOT_BETTER_THAN_RANDOM")

    effective_dd = max_dd if settled_count > 0 else bucket_max_dd
    if effective_dd > policy.maximum_drawdown_usdc:
        failed.append("BURN_IN_DRAWDOWN_EXCEEDED")
        hard_no_go.append("BURN_IN_DRAWDOWN_EXCEEDED")

    if hard_no_go:
        verdict = "NO_GO"
    elif insufficient_codes or failed:
        verdict = "INSUFFICIENT_EVIDENCE"
    else:
        verdict = "GO_PAPER_CANDIDATE"

    def _gate(name: str, codes: tuple[str, ...], evidence: str) -> dict[str, str]:
        if any(c in hard_no_go for c in codes):
            result = "FAIL"
        elif any(c in insufficient_codes for c in codes):
            result = "INSUFFICIENT_EVIDENCE"
        elif any(c in failed for c in codes):
            result = "FAIL"
        else:
            result = "PASS"
        return {"gate": name, "result": result, "evidence": evidence}

    gate_table = (
        _gate(
            "Data & Pricing Coverage",
            ("DATA_LABELED_CONDITIONS_INSUFFICIENT", "DATA_PRICING_COVERAGE_INSUFFICIENT"),
            f"labeled={labeled_cond}>={policy.minimum_labeled_conditions}, "
            f"pricing={pricing_cov:.1%}>={policy.minimum_pricing_coverage:.0%}",
        ),
        _gate(
            "Verified V2 Artifact & CLOB Skill",
            (
                "V2_ARTIFACT_TAMPERED_OR_INVALID",
                "V2_ARTIFACT_MISSING",
                "V2_ARTIFACT_NOT_GO",
                "V2_ARTIFACT_CLOB_BENCHMARK_MISSING",
                "V2_ARTIFACT_CLOB_COVERAGE_INSUFFICIENT",
                "V2_ARTIFACT_DOES_NOT_BEAT_CLOB",
            ),
            f"status={artifact_status}, "
            f"go={None if v2_artifact is None else v2_artifact.go_verdict}, "
            f"clob_brier={_fmt_opt(clob_brier)}, skill={_fmt_opt(brier_skill)}",
        ),
        _gate(
            "Promotion Integrity",
            ("PROMOTION_QUARANTINED", "MODEL_NOT_PROMOTED_FOR_PAPER"),
            f"state={gov_state}, perm={exec_perm}, reason={promo_reason}",
        ),
        _gate(
            "Burn-In Settled Sample",
            (
                "BURN_IN_SETTLED_SAMPLE_INSUFFICIENT",
                "BURN_IN_UNIQUE_CONDITIONS_INSUFFICIENT",
            ),
            f"attributed_settled={settled_count}>={policy.minimum_burn_in_trades}, "
            f"unique_conditions={settled_unique_cond_count}>={min_unique_conds}, "
            f"runs={list(evaluated_run_ids)}, excluded={excluded_count}",
        ),
        _gate(
            "Burn-In Expectancy & Drawdown",
            (
                "BURN_IN_EXPECTANCY_NOT_POSITIVE",
                "BURN_IN_DRAWDOWN_EXCEEDED",
                "BURN_IN_SETTLED_SAMPLE_INSUFFICIENT",
                "BURN_IN_UNIQUE_CONDITIONS_INSUFFICIENT",
            ),
            f"pnl={realized_pnl:+.4f}, "
            f"max_dd={effective_dd:.4f}<={policy.maximum_drawdown_usdc:.2f}",
        ),
        _gate(
            "Burn-In Calibration (Brier)",
            ("BURN_IN_BRIER_NOT_BETTER_THAN_RANDOM", "BURN_IN_PROBABILITY_EVIDENCE_MISSING"),
            f"brier={_fmt_opt(realized_brier)}<{policy.maximum_realized_brier:.2f} "
            f"(prob_samples={prob_sample_count}/{settled_count})",
        ),
    )

    return FiveMinBurnInAssetReport(
        asset=asset,
        verdict=verdict,
        v2_row_count=v2_rows,
        unique_conditions=unique_cond,
        labeled_unique_conditions=labeled_cond,
        pricing_coverage=pricing_cov,
        checkpoint_counts=cp_counts,
        artifact_status=artifact_status,
        artifact_error=artifact_error,
        model_id=None if v2_artifact is None else v2_artifact.model_id,
        model_family=None if v2_artifact is None else v2_artifact.model_family,
        selected_checkpoint=None if v2_artifact is None else v2_artifact.selected_checkpoint,
        artifact_checksum=None if v2_artifact is None else v2_artifact.artifact_checksum,
        offline_go_verdict=None if v2_artifact is None else v2_artifact.go_verdict,
        winner_brier=_opt_float(bench.get("winner_brier")),
        clob_brier=clob_brier,
        brier_skill_vs_clob=brier_skill,
        logloss_delta_vs_clob=ll_delta,
        offline_realized_ev=_opt_float(bench.get("offline_realized_ev")),
        governance_state=gov_state,
        execution_permission=exec_perm,
        promotion_id=promo_id,
        paper_execution_allowed=paper_allowed,
        promotion_reason=promo_reason,
        settled_trade_count=settled_count,
        open_trade_count=open_count,
        win_count=win_count,
        loss_count=loss_count,
        win_rate=win_rate,
        underdog_trade_count=underdog_count,
        underdog_win_rate=underdog_wr,
        underdog_realized_pnl=underdog_pnl,
        realized_pnl_usdc=realized_pnl,
        total_staked_usdc=total_staked,
        roi=roi,
        mean_kelly_applied_fraction=mean_kelly,
        max_drawdown_usdc=effective_dd,
        profit_factor=pf,
        realized_brier=realized_brier,
        realized_log_loss=realized_ll,
        top_abstain_reasons=top_abstains,
        gate_table=gate_table,
        failed_gates=tuple(failed),
        excluded_trade_count=excluded_count,
        excluded_trade_reasons=excluded_reasons,
        probability_sample_count=prob_sample_count,
        settled_unique_condition_count=settled_unique_cond_count,
        evaluated_paper_run_ids=evaluated_run_ids,
        mixed_paper_runs=mixed_runs,
    )


def _read_artifact_benchmarks(artifact: FiveMinRuntimeArtifact) -> dict[str, object]:
    try:
        raw = json.loads(Path(artifact.source_path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(raw, dict):
        return {}
    benchmarks = raw.get("benchmarks")
    if not isinstance(benchmarks, dict):
        return {}
    winner = benchmarks.get(artifact.model_family)
    clob = benchmarks.get("CLOB_IMPLIED_PROB")
    out: dict[str, object] = {}
    if isinstance(winner, dict):
        out["winner_brier"] = winner.get("brier")
        out["brier_skill_vs_clob"] = winner.get("brier_skill_vs_clob")
        out["logloss_delta_vs_clob"] = winner.get("logloss_delta_vs_clob")
        out["offline_realized_ev"] = winner.get("realized_after_cost_ev")
        out["matched_clob_count"] = winner.get("matched_clob_count")
        out["clob_coverage"] = winner.get("clob_coverage")
    if isinstance(clob, dict):
        out["clob_brier"] = clob.get("brier")
    return out


def _read_corpus_5m_stats(corpus_path: Path) -> dict[str, dict[str, object]]:
    empty = {
        asset.value: {
            "v2_row_count": 0,
            "unique_conditions": 0,
            "labeled_unique_conditions": 0,
            "pricing_coverage": 0.0,
            "checkpoint_counts": {str(t): 0 for t in CHECKPOINT_TARGETS_SECONDS_V2},
        }
        for asset in Asset
    }
    if not corpus_path.exists():
        return empty
    uri = f"file:{corpus_path.resolve().as_posix()}?mode=ro"
    try:
        with sqlite3.connect(uri, uri=True) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                """
                SELECT asset,condition_id,checkpoint_target_tte_seconds,payload_json,outcome_json
                FROM directional_checkpoint_observations
                WHERE horizon=? AND feature_schema_version=?
                """,
                (Horizon.FIVE_MINUTES.value, DIRECTIONAL_FEATURE_SCHEMA_V2),
            ).fetchall()
    except sqlite3.OperationalError:
        return empty

    by_asset: dict[str, list[sqlite3.Row]] = {asset.value: [] for asset in Asset}
    for row in rows:
        key = str(row["asset"])
        if key in by_asset:
            by_asset[key].append(row)

    out: dict[str, dict[str, object]] = {}
    for asset in Asset:
        arows = by_asset[asset.value]
        conds: set[str] = set()
        labeled: set[str] = set()
        cp_counts = {str(t): 0 for t in CHECKPOINT_TARGETS_SECONDS_V2}
        both_priced = 0
        for row in arows:
            cid = str(row["condition_id"])
            conds.add(cid)
            t_key = str(row["checkpoint_target_tte_seconds"])
            cp_counts[t_key] = cp_counts.get(t_key, 0) + 1
            payload = _safe_json(row["payload_json"])
            outcome = _safe_json(row["outcome_json"])
            if isinstance(outcome.get("outcome_up"), bool):
                labeled.add(cid)
            val = payload.get("valuation_pricing")
            if isinstance(val, dict):
                up_ff = _opt_float(val.get("up_fill_fraction"))
                down_ff = _opt_float(val.get("down_fill_fraction"))
                full_fill = (
                    up_ff is not None
                    and down_ff is not None
                    and 1.0 - 1e-9 <= up_ff <= 1.0 + 1e-9
                    and 1.0 - 1e-9 <= down_ff <= 1.0 + 1e-9
                )
                if (
                    full_fill
                    and val.get("up_all_in_cost") is not None
                    and val.get("down_all_in_cost") is not None
                ):
                    both_priced += 1
        out[asset.value] = {
            "v2_row_count": len(arows),
            "unique_conditions": len(conds),
            "labeled_unique_conditions": len(labeled),
            "pricing_coverage": (both_priced / len(arows)) if arows else 0.0,
            "checkpoint_counts": cp_counts,
        }
    return out


def _read_paper_5m_rows(
    paper_path: Path,
) -> tuple[dict[str, list[dict[str, object]]], dict[str, Counter[str]]]:
    trades_by_asset: dict[str, list[dict[str, object]]] = {asset.value: [] for asset in Asset}
    abstains_by_asset: dict[str, Counter[str]] = {asset.value: Counter() for asset in Asset}
    if not paper_path.exists():
        return trades_by_asset, abstains_by_asset
    uri = f"file:{paper_path.resolve().as_posix()}?mode=ro"
    try:
        with sqlite3.connect(uri, uri=True) as conn:
            conn.row_factory = sqlite3.Row
            trade_rows = conn.execute(
                """
                SELECT t.trade_id, t.condition_id, t.asset, t.side, t.status,
                       t.payload_json, t.observed_at,
                       s.realized_paper_pnl AS settled_pnl,
                       s.win_loss AS settled_win_loss,
                       s.official_winning_side AS settled_winning_side,
                       s.cost_basis_usdc AS settled_cost_basis,
                       s.settled_at AS settled_at
                FROM paper_trade_snapshots t
                LEFT JOIN paper_trade_settlements s ON t.trade_id = s.trade_id
                WHERE t.strategy=? AND t.horizon=?
                ORDER BY t.observed_at ASC, t.trade_id ASC
                """,
                ("DIRECTIONAL_EDGE", Horizon.FIVE_MINUTES.value),
            ).fetchall()
            abstain_rows = conn.execute(
                """
                SELECT asset, reason
                FROM paper_abstains
                WHERE strategy=? AND horizon=?
                """,
                ("DIRECTIONAL_EDGE", Horizon.FIVE_MINUTES.value),
            ).fetchall()
    except sqlite3.OperationalError:
        return trades_by_asset, abstains_by_asset

    for row in trade_rows:
        key = str(row["asset"])
        if key in trades_by_asset:
            trades_by_asset[key].append(dict(row))
    for row in abstain_rows:
        key = str(row["asset"])
        if key in abstains_by_asset:
            abstains_by_asset[key][str(row["reason"])] += 1
    return trades_by_asset, abstains_by_asset


def _trade_attribution_exclusion_reason(
    row: dict[str, object],
    payload: dict[str, object],
    *,
    v2_artifact: FiveMinRuntimeArtifact | None,
    promo_decision: ModelGovernanceDecision | None,
    report_now: datetime | None = None,
) -> str | None:
    """Return an explicit exclusion reason if a trade cannot be attributed to the active model."""

    if v2_artifact is None:
        return "NO_ACTIVE_V2_ARTIFACT"
    trade_checksum = payload.get("model_artifact_checksum")
    if not isinstance(trade_checksum, str) or not trade_checksum.strip():
        return "MISSING_ARTIFACT_CHECKSUM"
    if trade_checksum.strip() != v2_artifact.artifact_checksum:
        return "ARTIFACT_CHECKSUM_MISMATCH"

    trade_model = payload.get("model_version")
    if not isinstance(trade_model, str) or not trade_model.strip():
        return "MISSING_MODEL_VERSION"
    if trade_model.strip() != v2_artifact.model_id:
        return "MODEL_VERSION_MISMATCH"

    if promo_decision is not None and promo_decision.promotion_id is not None:
        trade_promo = payload.get("promotion_id")
        if not isinstance(trade_promo, str) or not trade_promo.strip():
            return "MISSING_PROMOTION_ID"
        if trade_promo.strip() != promo_decision.promotion_id:
            return "PROMOTION_ID_MISMATCH"

    policy_obj = payload.get("decision_policy")
    if not isinstance(policy_obj, dict):
        return "MISSING_DECISION_POLICY"
    trade_edge = _opt_float(policy_obj.get("min_net_edge"))
    trade_buf = _opt_float(policy_obj.get("uncertainty_buffer"))
    if (
        trade_edge is None
        or trade_buf is None
        or abs(trade_edge - v2_artifact.min_net_edge) > 1e-6
        or abs(trade_buf - v2_artifact.uncertainty_buffer) > 1e-6
    ):
        return "DECISION_POLICY_MISMATCH"

    policy_cp = _opt_float(policy_obj.get("target_checkpoint_seconds"))
    payload_cp = _opt_float(payload.get("selected_checkpoint"))
    if policy_cp is None and payload_cp is None:
        return "MISSING_CHECKPOINT_POLICY"
    if policy_cp is not None and abs(policy_cp - float(v2_artifact.selected_checkpoint)) > 1e-6:
        return "CHECKPOINT_POLICY_MISMATCH"
    if payload_cp is not None and abs(payload_cp - float(v2_artifact.selected_checkpoint)) > 1e-6:
        return "CHECKPOINT_POLICY_MISMATCH"

    policy_tol = _opt_float(policy_obj.get("checkpoint_tolerance_seconds"))
    payload_tol = _opt_float(payload.get("checkpoint_tolerance_seconds"))
    if policy_tol is None and payload_tol is None:
        return "MISSING_CHECKPOINT_POLICY"
    if (
        policy_tol is not None
        and abs(policy_tol - float(v2_artifact.checkpoint_tolerance_seconds)) > 1e-6
    ):
        return "CHECKPOINT_POLICY_MISMATCH"
    if (
        payload_tol is not None
        and abs(payload_tol - float(v2_artifact.checkpoint_tolerance_seconds)) > 1e-6
    ):
        return "CHECKPOINT_POLICY_MISMATCH"

    trade_ts = _parse_iso_utc(payload.get("decision_at") or row.get("observed_at"))
    if trade_ts is None:
        return "MISSING_TRADE_TIMESTAMP"
    window_end = _parse_iso_utc(payload.get("window_end"))
    if window_end is None:
        return "MISSING_WINDOW_END"
    actual_tte = (window_end - trade_ts).total_seconds()
    if (
        actual_tte <= 0.0
        or abs(actual_tte - float(v2_artifact.selected_checkpoint))
        > float(v2_artifact.checkpoint_tolerance_seconds) + 1e-6
    ):
        return "CHECKPOINT_TIMING_OUT_OF_WINDOW"
    if report_now is not None and trade_ts > report_now:
        return "AFTER_REPORT_TIMESTAMP"
    settled_ts = _parse_iso_utc(row.get("settled_at") or payload.get("settled_at"))
    if report_now is not None and settled_ts is not None and settled_ts > report_now:
        return "SETTLED_AFTER_REPORT_TIMESTAMP"
    freeze_cutoff = v2_artifact.trained_through
    if promo_decision is not None and promo_decision.promoted_at is not None:
        freeze_cutoff = max(freeze_cutoff, promo_decision.promoted_at)
    if trade_ts <= freeze_cutoff:
        return "BEFORE_MODEL_FREEZE_OR_PROMOTION"

    return None


def _aggregate_attributed_paper_stats(
    *,
    rows: list[dict[str, object]],
    abstains: Counter[str],
    v2_artifact: FiveMinRuntimeArtifact | None,
    promo_decision: ModelGovernanceDecision | None,
    report_now: datetime | None = None,
) -> dict[str, object]:
    open_count = 0
    pnls: list[float] = []
    bucket_pnls: list[float] = []
    stakes: list[float] = []
    wins = 0
    losses = 0
    underdog_count = 0
    underdog_wins = 0
    underdog_pnl = 0.0
    kelly_fracs: list[float] = []
    brier_terms: list[float] = []
    ll_terms: list[float] = []
    settled_condition_ids: set[str] = set()
    evaluated_run_ids: set[str] = set()
    excluded_reasons: Counter[str] = Counter()

    for row in rows:
        status = str(row["status"]).upper()
        payload = _safe_json(row["payload_json"])
        is_settled = status == "SETTLED" or row["settled_win_loss"] is not None
        raw_pnl = _opt_float(row["settled_pnl"])
        if raw_pnl is None:
            raw_pnl = _opt_float(payload.get("realized_paper_pnl")) or 0.0
        trade_ts = _parse_iso_utc(payload.get("decision_at") or row.get("observed_at"))
        settled_ts = _parse_iso_utc(row.get("settled_at") or payload.get("settled_at"))
        is_after_report = report_now is not None and (
            (trade_ts is not None and trade_ts > report_now)
            or (settled_ts is not None and settled_ts > report_now)
        )
        if is_settled and not is_after_report:
            bucket_pnls.append(raw_pnl)

        exclusion = _trade_attribution_exclusion_reason(
            row,
            payload,
            v2_artifact=v2_artifact,
            promo_decision=promo_decision,
            report_now=report_now,
        )
        if exclusion is not None:
            excluded_reasons[exclusion] += 1
            continue

        run_id_raw = payload.get("paper_run_id")
        run_id = (
            run_id_raw.strip()
            if isinstance(run_id_raw, str) and run_id_raw.strip()
            else "UNSPECIFIED"
        )
        evaluated_run_ids.add(run_id)

        kelly_f = _opt_float(payload.get("kelly_applied_fraction"))
        if kelly_f is not None:
            kelly_fracs.append(kelly_f)
        if not is_settled:
            if status == "OPEN":
                open_count += 1
            continue

        cond_id_raw = row.get("condition_id") or payload.get("condition_id")
        if isinstance(cond_id_raw, str) and cond_id_raw.strip():
            settled_condition_ids.add(cond_id_raw.strip())

        win_loss = str(row["settled_win_loss"] or payload.get("win_loss") or "").upper()
        pnl = raw_pnl
        stake = _opt_float(row["settled_cost_basis"])
        if stake is None:
            stake = (
                _opt_float(payload.get("cost_basis_usdc"))
                or _opt_float(payload.get("stake"))
                or 0.0
            )

        pnls.append(pnl)
        stakes.append(max(0.0, stake))
        won = win_loss == "WIN" or (win_loss == "" and pnl > 0.0)
        if won:
            wins += 1
        else:
            losses += 1

        is_underdog = bool(payload.get("underdog_selected"))
        side = str(row["side"]).upper()
        p_up = _opt_float(payload.get("p_up"))
        if not is_underdog and p_up is not None:
            selected_p = p_up if side == "UP" else (1.0 - p_up)
            is_underdog = selected_p < 0.50
        if is_underdog:
            underdog_count += 1
            underdog_pnl += pnl
            if won:
                underdog_wins += 1

        if p_up is not None and 0.0 <= p_up <= 1.0:
            winning_side = str(row["settled_winning_side"] or "").upper()
            if winning_side in {"UP", "DOWN"}:
                y_up = 1.0 if winning_side == "UP" else 0.0
            else:
                y_up = 1.0 if ((side == "UP" and won) or (side == "DOWN" and not won)) else 0.0
            brier_terms.append((p_up - y_up) ** 2)
            clipped = min(1.0 - _NEAR_ZERO, max(_NEAR_ZERO, p_up))
            ll_terms.append(
                -(y_up * math.log(clipped) + (1.0 - y_up) * math.log(1.0 - clipped))
            )

    settled = len(pnls)
    total_pnl = sum(pnls)
    total_staked = sum(stakes)
    gross_wins = sum(val for val in pnls if val > 0.0)
    gross_losses = sum(-val for val in pnls if val < 0.0)
    pf: float | None = None
    if settled > 0:
        if gross_losses > _NEAR_ZERO:
            pf = gross_wins / gross_losses
        elif gross_wins > _NEAR_ZERO:
            pf = 999.0
        else:
            pf = 0.0

    sorted_runs = sorted(evaluated_run_ids)
    return {
        "settled_trade_count": settled,
        "settled_unique_condition_count": len(settled_condition_ids),
        "open_trade_count": open_count,
        "excluded_trade_count": sum(excluded_reasons.values()),
        "excluded_trade_reasons": dict(sorted(excluded_reasons.items())),
        "evaluated_paper_run_ids": sorted_runs,
        "mixed_paper_runs": len(sorted_runs) > 1,
        "probability_sample_count": len(brier_terms),
        "win_count": wins,
        "loss_count": losses,
        "win_rate": (wins / settled) if settled else None,
        "underdog_trade_count": underdog_count,
        "underdog_win_rate": (underdog_wins / underdog_count) if underdog_count else None,
        "underdog_realized_pnl": underdog_pnl,
        "realized_pnl_usdc": total_pnl,
        "total_staked_usdc": total_staked,
        "roi": (total_pnl / total_staked) if total_staked > _NEAR_ZERO else None,
        "mean_kelly_applied_fraction": (
            sum(kelly_fracs) / len(kelly_fracs) if kelly_fracs else None
        ),
        "max_drawdown_usdc": _max_drawdown(pnls),
        "bucket_max_drawdown_usdc": _max_drawdown(bucket_pnls),
        "profit_factor": pf,
        "realized_brier": (sum(brier_terms) / len(brier_terms)) if brier_terms else None,
        "realized_log_loss": (sum(ll_terms) / len(ll_terms)) if ll_terms else None,
        "top_abstain_reasons": abstains.most_common(5),
    }


def _max_drawdown(pnls: list[float]) -> float:
    equity = peak = worst = 0.0
    for pnl in pnls:
        equity += pnl
        peak = max(peak, equity)
        worst = max(worst, peak - equity)
    return worst


def _safe_json(raw: object) -> dict[str, object]:
    if not isinstance(raw, str) or not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _opt_float(raw: object) -> float | None:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        val = float(str(raw))
    except (TypeError, ValueError):
        return None
    return val if math.isfinite(val) else None


def _opt_int(raw: object) -> int | None:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        return int(str(raw))
    except (TypeError, ValueError):
        return None


def _parse_iso_utc(raw: object) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        dt = datetime.fromisoformat(raw.strip())
    except ValueError:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


def _fmt_opt(value: float | None) -> str:
    return "NA" if value is None else f"{value:.4f}"


def _fmt_pct(value: float | None) -> str:
    return "NA" if value is None else f"{value:.1%}"
