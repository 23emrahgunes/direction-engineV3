"""Stage 5 unit & integration tests: 4-asset 5m burn-in audit, CLI report, and dashboard API."""

from __future__ import annotations

import importlib.util
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from direction_engine_v3.app.dashboard import (
    build_directional_runtime_status,
    build_model_governance_status,
    build_paper_performance,
)
from direction_engine_v3.domain import Asset, Horizon
from direction_engine_v3.evaluation import (
    FIVE_MIN_BURN_IN_SCHEMA_VERSION,
    FiveMinBurnInPolicy,
    render_5m_burn_in_markdown,
    run_5m_burn_in_audit,
)
from direction_engine_v3.features import DIRECTIONAL_FEATURE_SCHEMA_V2
from direction_engine_v3.models import (
    FIVE_MIN_ARTIFACT_SCHEMA_VERSION,
    ModelExecutionPermission,
    ModelGovernanceState,
    ModelPromotionRecord,
    compute_v2_artifact_checksum,
    save_promotion_record,
)
from direction_engine_v3.shadow.storage import SQLiteShadowRepository
from direction_engine_v3.storage import SQLiteDirectionalCorpusRepository, SQLitePaperRepository

NOW = datetime(2026, 7, 10, 12, 0, tzinfo=UTC)
TRAINED_THROUGH = datetime(2026, 7, 1, 12, 0, tzinfo=UTC)


def _write_v2_artifact(
    art_dir: Path,
    *,
    asset: Asset,
    go_verdict: str = "GO",
    brier_skill_vs_clob: float = 0.14,
    tamper: bool = False,
) -> tuple[Path, dict[str, object]]:
    payload: dict[str, object] = {
        "artifact_schema_version": FIVE_MIN_ARTIFACT_SCHEMA_VERSION,
        "model_id": f"FIVE_MIN_{asset.value}_60S_RESIDUAL_LOGISTIC_ON_PHI",
        "asset": asset.value,
        "horizon": "5m",
        "feature_schema_version": DIRECTIONAL_FEATURE_SCHEMA_V2,
        "selected_checkpoint": 60,
        "selected_regularization": "strong",
        "l2_penalty": 0.3,
        "dataset": {
            "asset": asset.value,
            "horizon": "5m",
            "unique_conditions": 180,
            "latest": TRAINED_THROUGH.isoformat(),
            "checkpoint_counts": {"60": 180},
        },
        "model": {
            "family": "RESIDUAL_LOGISTIC_ON_PHI",
            "feature_names": ["ptb_normalized_distance"],
            "coefficients": [0.8],
            "intercept": 0.0,
            "phi_weight": 1.0,
            "scaler": {"means": [0.0], "scales": [0.002]},
            "platt_calibrator": None,
        },
        "decision_policy": {
            "min_net_edge": 0.03,
            "uncertainty_buffer": 0.01,
            "selection_rule": "argmax_two_sided_net_edge_with_abstain",
        },
        "benchmarks": {
            "CLOB_IMPLIED_PROB": {"brier": 0.18, "log_loss": 0.54},
            "RESIDUAL_LOGISTIC_ON_PHI": {
                "brier": 0.18 * (1.0 - brier_skill_vs_clob),
                "log_loss": 0.48,
                "brier_skill_vs_clob": brier_skill_vs_clob,
                "logloss_delta_vs_clob": -0.06,
                "realized_after_cost_ev": 0.09,
                "matched_clob_count": 50,
                "clob_coverage": 0.95,
            },
        },
        "go_no_go": {
            "verdict": go_verdict,
            "marker": f"FIVE_MIN_{asset.value}_{go_verdict}",
            "failed_gates": [] if go_verdict == "GO" else ["CALIBRATION_ECE_TOO_HIGH"],
            "gate_table": [],
        },
        "artifact_status": "RESEARCH_ONLY",
        "execution_permission": "NONE",
        "real_order_submission": False,
    }
    payload["artifact_checksum"] = compute_v2_artifact_checksum(payload)
    if tamper:
        payload["model"]["intercept"] = 9.99  # type: ignore[index]
    path = art_dir / f"{asset.value.lower()}_5m_v2_artifact.json"
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return path, payload


def _seed_v2_corpus(repo: SQLiteDirectionalCorpusRepository, *, asset: Asset, count: int) -> None:
    base_ts = datetime(2026, 7, 5, 0, 0, tzinfo=UTC)
    for idx in range(count):
        cond_id = f"{asset.value.lower()}-cond-{idx:03d}"
        ts = base_ts + timedelta(minutes=5 * idx)
        repo.save_checkpoint_observation(
            checkpoint_id=f"{cond_id}-60s",
            asset=asset,
            horizon=Horizon.FIVE_MINUTES,
            condition_id=cond_id,
            checkpoint_target_tte_seconds=60,
            feature_schema_version=DIRECTIONAL_FEATURE_SCHEMA_V2,
            observed_at=ts,
            actual_tte_seconds=60,
            payload={
                "valuation_pricing": {
                    "up_all_in_cost": 0.52,
                    "down_all_in_cost": 0.50,
                    "up_fill_fraction": 1.0,
                    "down_fill_fraction": 1.0,
                    "implied_p_up_mid": 0.51,
                }
            },
        )
        resolved = ts + timedelta(seconds=65)
        repo.attach_verified_outcome_to_condition_once(
            condition_id=cond_id,
            outcome={
                "settlement_source_kind": "OFFICIAL",
                "outcome_up": (idx % 2 == 0),
                "official_resolved_at": resolved.isoformat(),
            },
            official_resolved_at=resolved,
            attached_at=resolved + timedelta(seconds=1),
        )


def _seed_settled_trades(
    paper: SQLitePaperRepository,
    *,
    asset: Asset,
    count: int,
    losing_streak: bool = False,
    artifact_checksum: str | None = None,
    promotion_id: str | None = None,
    model_version: str | None = None,
) -> None:
    base_ts = datetime(2026, 7, 6, 0, 0, tzinfo=UTC)
    for idx in range(count):
        ts = base_ts + timedelta(minutes=5 * idx)
        is_underdog = (idx % 4 == 0)
        if losing_streak:
            won = False
            side = "UP"
            p_up = "0.75"
            stake = "1.50"
            pnl = "-1.50"
        elif is_underdog:
            # Underdog DOWN at 0.25 with p_up=0.60 (p_down=0.40); wins on 3 of 4 underdogs
            side = "DOWN"
            p_up = "0.60"
            won = (idx % 8 != 4)
            stake = "1.25"
            pnl = "3.75" if won else "-1.25"
        else:
            side = "UP" if (idx % 2 == 0) else "DOWN"
            p_up = "0.80" if side == "UP" else "0.20"
            won = (idx % 5 != 1)
            stake = "1.60"
            pnl = "1.00" if won else "-1.60"

        payload: dict[str, object] = {
            "side": side,
            "p_up": p_up,
            "stake": stake,
            "cost_basis_usdc": stake,
            "realized_paper_pnl": pnl,
            "win_loss": "WIN" if won else "LOSS",
            "underdog_selected": is_underdog,
            "kelly_applied_fraction": "0.042000",
            "kelly_target_stake_usdc": stake,
            "real_order_submission": False,
        }
        if artifact_checksum is not None:
            payload["model_artifact_checksum"] = artifact_checksum
            payload["selected_checkpoint"] = 60
            payload["checkpoint_tolerance_seconds"] = 12.0
            payload["decision_at"] = ts.isoformat()
            payload["window_end"] = (ts + timedelta(seconds=60)).isoformat()
            payload["decision_policy"] = {
                "min_net_edge": "0.03",
                "uncertainty_buffer": "0.01",
                "target_checkpoint_seconds": "60",
                "checkpoint_tolerance_seconds": "12.0",
            }
        if promotion_id is not None:
            payload["promotion_id"] = promotion_id
        if model_version is not None:
            payload["model_version"] = model_version

        paper.save_trade_snapshot(
            trade_id=f"tr-{asset.value.lower()}-{idx:03d}",
            decision_id=f"dec-{asset.value.lower()}-{idx:03d}",
            strategy="DIRECTIONAL_EDGE",
            asset=asset.value,
            horizon="5m",
            condition_id=f"{asset.value.lower()}-burn-{idx:03d}",
            side=side,
            status="SETTLED",
            observed_at=ts,
            payload=payload,
        )


def test_four_asset_burn_in_audit_and_cli_report(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    art_dir = tmp_path / "artifacts"
    rep_dir = tmp_path / "reports"
    data_dir.mkdir()
    art_dir.mkdir()

    corpus = SQLiteDirectionalCorpusRepository(data_dir / "directional_corpus.sqlite3")
    paper = SQLitePaperRepository(data_dir / "paper.sqlite3")
    corpus.initialize()
    paper.initialize()

    # BTC: Full GO_PAPER_CANDIDATE
    _seed_v2_corpus(corpus, asset=Asset.BTC, count=35)
    btc_art_path, btc_payload = _write_v2_artifact(art_dir, asset=Asset.BTC, go_verdict="GO")
    promo_store = art_dir / "promotions.json"
    save_promotion_record(
        promo_store,
        ModelPromotionRecord(
            promotion_id="promo-btc-burn",
            asset=Asset.BTC,
            horizon=Horizon.FIVE_MINUTES,
            model_id=str(btc_payload["model_id"]),
            artifact_checksum=str(btc_payload["artifact_checksum"]),
            artifact_path=str(btc_art_path),
            state=ModelGovernanceState.LIMITED_PAPER,
            execution_permission=ModelExecutionPermission.LIMITED_PAPER,
            promoted_at=TRAINED_THROUGH,
            promoted_by="quant-op",
            go_verdict="GO",
            reason="GO_VERIFIED",
        ),
    )
    _seed_settled_trades(
        paper,
        asset=Asset.BTC,
        count=24,
        losing_streak=False,
        artifact_checksum=str(btc_payload["artifact_checksum"]),
        promotion_id="promo-btc-burn",
        model_version=str(btc_payload["model_id"]),
    )
    paper.save_abstain(
        abstain_id="abs-btc-1",
        strategy="DIRECTIONAL_EDGE",
        asset="BTC",
        horizon="5m",
        condition_id="btc-c1",
        reason="SPREAD_TOO_WIDE",
        payload={},
        observed_at=NOW,
    )

    # ETH: Valid GO artifact, but only 5 settled trades -> INSUFFICIENT_EVIDENCE
    _seed_v2_corpus(corpus, asset=Asset.ETH, count=35)
    _, eth_payload = _write_v2_artifact(art_dir, asset=Asset.ETH, go_verdict="GO")
    _seed_settled_trades(
        paper,
        asset=Asset.ETH,
        count=5,
        losing_streak=False,
        artifact_checksum=str(eth_payload["artifact_checksum"]),
        model_version=str(eth_payload["model_id"]),
    )

    # SOL: Tampered artifact + heavy drawdown (> $6) -> NO_GO
    _seed_v2_corpus(corpus, asset=Asset.SOL, count=35)
    _write_v2_artifact(art_dir, asset=Asset.SOL, go_verdict="GO", tamper=True)
    _seed_settled_trades(paper, asset=Asset.SOL, count=6, losing_streak=True)

    # XRP: No data yet -> INSUFFICIENT_EVIDENCE

    report = run_5m_burn_in_audit(
        data_dir=data_dir,
        artifact_dir=art_dir,
        promotion_store_path=promo_store,
        policy=FiveMinBurnInPolicy(minimum_labeled_conditions=30, minimum_burn_in_trades=20),
        now=NOW,
    )
    assert report.schema_version == FIVE_MIN_BURN_IN_SCHEMA_VERSION
    assert report.overall_verdict == "PARTIAL_GO_PAPER_CANDIDATE"
    assert report.ready_assets == ("BTC",)
    assert set(report.insufficient_evidence_assets) == {"ETH", "XRP"}
    assert report.no_go_assets == ("SOL",)

    btc = report.assets["BTC"]
    assert btc.verdict == "GO_PAPER_CANDIDATE"
    assert btc.brier_skill_vs_clob == pytest.approx(0.14)
    assert btc.execution_permission == "LIMITED_PAPER"
    assert btc.settled_trade_count == 24
    assert btc.underdog_trade_count == 6
    assert btc.underdog_realized_pnl > 0.0
    assert btc.realized_pnl_usdc > 0.0
    assert btc.mean_kelly_applied_fraction == pytest.approx(0.042)
    assert btc.realized_brier is not None and btc.realized_brier < 0.25
    assert btc.top_abstain_reasons == (("SPREAD_TOO_WIDE", 1),)

    eth = report.assets["ETH"]
    assert eth.verdict == "INSUFFICIENT_EVIDENCE"
    assert "BURN_IN_SETTLED_SAMPLE_INSUFFICIENT" in eth.failed_gates

    sol = report.assets["SOL"]
    assert sol.verdict == "NO_GO"
    assert "V2_ARTIFACT_TAMPERED_OR_INVALID" in sol.failed_gates
    assert "BURN_IN_DRAWDOWN_EXCEEDED" in sol.failed_gates

    # Verify Markdown rendering and scripts/burn_in_5m_report.py CLI
    md = render_5m_burn_in_markdown(report)
    assert "# 4-Asset 5m Burn-In & Go/No-Go Report" in md
    assert "GO_PAPER_CANDIDATE" in md
    assert "real_order_submission=False" in md

    script_path = Path(__file__).resolve().parents[2] / "scripts" / "burn_in_5m_report.py"
    spec = importlib.util.spec_from_file_location("burn_in_5m_report", script_path)
    assert spec is not None and spec.loader is not None
    cli_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli_mod)

    cli_out = cli_mod.run_cli(
        data_dir=data_dir,
        artifact_dir=art_dir,
        promotion_store_path=promo_store,
        report_dir=rep_dir,
        policy=FiveMinBurnInPolicy(minimum_labeled_conditions=30, minimum_burn_in_trades=20),
    )
    assert cli_out["status"] == "FIVE_MINUTE_BURN_IN_REPORT_WRITTEN"
    assert cli_out["real_order_submission"] is False
    assert Path(cli_out["json_report_path"]).exists()
    assert Path(cli_out["markdown_report_path"]).exists()


def test_dashboard_builders_expose_stage5_v2_promotion_underdog_and_kelly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_dir = tmp_path / "data"
    art_dir = tmp_path / "artifacts"
    data_dir.mkdir()
    art_dir.mkdir()
    monkeypatch.setenv("RUNTIME_DATA_DIR", str(data_dir))
    monkeypatch.setenv("RUNTIME_MODEL_ARTIFACT_DIR", str(art_dir))

    corpus = SQLiteDirectionalCorpusRepository(data_dir / "directional_corpus.sqlite3")
    paper = SQLitePaperRepository(data_dir / "paper.sqlite3")
    shadow = SQLiteShadowRepository(data_dir / "shadow_evidence.sqlite3")
    corpus.initialize()
    paper.initialize()
    shadow.initialize()

    _seed_v2_corpus(corpus, asset=Asset.BTC, count=35)
    btc_art_path, btc_payload = _write_v2_artifact(art_dir, asset=Asset.BTC, go_verdict="GO")
    save_promotion_record(
        art_dir / "promotions.json",
        ModelPromotionRecord(
            promotion_id="promo-dash-btc",
            asset=Asset.BTC,
            horizon=Horizon.FIVE_MINUTES,
            model_id=str(btc_payload["model_id"]),
            artifact_checksum=str(btc_payload["artifact_checksum"]),
            artifact_path=str(btc_art_path),
            state=ModelGovernanceState.LIMITED_PAPER,
            execution_permission=ModelExecutionPermission.LIMITED_PAPER,
            promoted_at=TRAINED_THROUGH,
            promoted_by="quant-op",
            go_verdict="GO",
            reason="GO_VERIFIED",
        ),
    )
    _seed_settled_trades(
        paper,
        asset=Asset.BTC,
        count=24,
        losing_streak=False,
        artifact_checksum=str(btc_payload["artifact_checksum"]),
        promotion_id="promo-dash-btc",
        model_version=str(btc_payload["model_id"]),
    )

    shadow.append_event(
        event_id="ev-btc-dir-1",
        window_id="win-1",
        event_type="STRATEGY_EVALUATION",
        bucket_key="BTC-5m",
        observed_at=NOW,
        payload={
            "strategy": "DIRECTIONAL_EDGE",
            "action": "TRADE",
            "reason": "PRE_RISK_CANDIDATE",
            "model_state": "SHADOW_CANDIDATE",
            "model_version": str(btc_payload["model_id"]),
            "model_artifact_checksum": str(btc_payload["artifact_checksum"]),
            "model_family": "RESIDUAL_LOGISTIC_ON_PHI",
            "model_governance_state": "LIMITED_PAPER",
            "execution_permission": "LIMITED_PAPER",
            "promotion_id": "promo-dash-btc",
            "selected_side": "DOWN",
            "net_edge": "0.14",
            "decision_audit": {
                "version": "DIRECTIONAL_DECISION_AUDIT_V1",
                "pricing": {
                    "up_net_edge": "-0.13",
                    "down_net_edge": "0.14",
                    "underdog_selected": True,
                },
            },
            "directional_execution": {
                "kelly_applied_fraction": "0.046667",
                "kelly_target_stake_usdc": "1.8667",
                "underdog_selected": True,
            },
        },
    )

    gov = build_model_governance_status()
    assert gov["real_order_submission"] is False
    v2_reg = gov["five_minute_v2_registry"]
    assert isinstance(v2_reg, dict)
    assert v2_reg["assets"]["BTC"]["verdict"] == "GO_PAPER_CANDIDATE"  # type: ignore[index]
    btc_gov_bucket = next(
        b for b in gov["buckets"] if b["asset"] == "BTC" and b["horizon"] == "5m"  # type: ignore[union-attr]
    )
    assert btc_gov_bucket["execution_permission"] == "LIMITED_PAPER"
    assert btc_gov_bucket["promotion_id"] == "promo-dash-btc"

    perf = build_paper_performance(strategy="DIRECTIONAL_EDGE")
    burn_metrics = perf["five_minute_burn_in_metrics"]
    assert isinstance(burn_metrics, dict)
    assert burn_metrics["underdog_trade_count"] == 6
    assert burn_metrics["mean_kelly_applied_fraction"] == pytest.approx(0.042)
    assert burn_metrics["per_asset_5m"]["BTC"]["verdict"] == "GO_PAPER_CANDIDATE"  # type: ignore[index]

    dir_status = build_directional_runtime_status()
    btc_status = next(
        b for b in dir_status["buckets"] if b["asset"] == "BTC" and b["horizon"] == "5m"  # type: ignore[union-attr]
    )
    assert btc_status["model_artifact_checksum"] == btc_payload["artifact_checksum"]
    assert btc_status["model_family"] == "RESIDUAL_LOGISTIC_ON_PHI"
    assert btc_status["execution_permission"] == "LIMITED_PAPER"
    assert btc_status["up_net_edge"] == "-0.13"
    assert btc_status["down_net_edge"] == "0.14"
    assert btc_status["underdog_selected"] is True
    assert btc_status["kelly_applied_fraction"] == "0.046667"
    assert btc_status["kelly_target_stake_usdc"] == "1.8667"
