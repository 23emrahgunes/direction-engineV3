"""Offline 4-asset 5m model training, calibration, and 3-way benchmark CLI.

Reads directional_checkpoint_observations in read-only mode for BTC, ETH, SOL,
and XRP 5m buckets independently (zero cross-asset pooling), writes Markdown
benchmark reports and SHA-256 self-verifying RESEARCH_ONLY JSON artifacts.
Does NOT alter PAPER/LIVE permissions or submit orders.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from direction_engine_v3.domain import Asset
from direction_engine_v3.evaluation.five_minute_trainer import (
    DEFAULT_MIN_NET_EDGE,
    DEFAULT_UNCERTAINTY_BUFFER,
    FIVE_MIN_CHECKPOINT_TARGETS,
    MINIMUM_FINAL_HOLDOUT_CONDITIONS,
    render_5m_benchmark_markdown,
    run_5m_training_pipeline,
)
from direction_engine_v3.features import DIRECTIONAL_FEATURE_SCHEMA_V2


def _resolve_code_sha(explicit: str | None) -> str:
    if explicit and explicit.strip():
        return explicit.strip()
    try:
        completed = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            check=True,
            capture_output=True,
            text=True,
            cwd=Path(__file__).resolve().parents[1],
        )
        sha = completed.stdout.strip()
        if sha:
            return sha
    except (OSError, subprocess.SubprocessError):
        pass
    return "unknown"


def _target_assets(asset_arg: str) -> tuple[Asset, ...]:
    normalized = asset_arg.strip().upper()
    if normalized == "ALL":
        return tuple(Asset)
    return (Asset(normalized),)


def _parse_checkpoints(raw: str | None) -> tuple[int, ...]:
    if raw is None or not raw.strip():
        return FIVE_MIN_CHECKPOINT_TARGETS
    parsed = tuple(dict.fromkeys(int(part.strip()) for part in raw.split(",") if part.strip()))
    if not parsed or any(target not in FIVE_MIN_CHECKPOINT_TARGETS for target in parsed):
        allowed = ",".join(str(t) for t in FIVE_MIN_CHECKPOINT_TARGETS)
        raise ValueError(f"--checkpoints must be a comma-separated subset of {allowed}")
    return parsed


def run_cli(
    *,
    db_path: Path,
    asset_arg: str,
    schema_version: str,
    min_net_edge: float,
    uncertainty_buffer: float,
    minimum_final_conditions: int,
    artifact_dir: Path,
    report_dir: Path,
    code_sha: str,
    checkpoint_targets: tuple[int, ...] = FIVE_MIN_CHECKPOINT_TARGETS,
) -> dict[str, object]:
    artifact_dir.mkdir(parents=True, exist_ok=True)
    report_dir.mkdir(parents=True, exist_ok=True)
    assets = _target_assets(asset_arg)
    summary_by_asset: dict[str, dict[str, object]] = {}
    for asset in assets:
        result = run_5m_training_pipeline(
            db_path,
            asset=asset,
            code_sha=code_sha,
            schema_version=schema_version,
            minimum_final_conditions=minimum_final_conditions,
            min_net_edge=min_net_edge,
            uncertainty_buffer=uncertainty_buffer,
            checkpoint_targets=checkpoint_targets,
        )
        report_path = report_dir / f"five_min_{asset.value.lower()}_benchmark.md"
        report_path.write_text(render_5m_benchmark_markdown(result), encoding="utf-8")

        artifact_path: Path | None = None
        if result.artifact_payload is not None:
            artifact_path = artifact_dir / f"{asset.value.lower()}_5m_v2_artifact.json"
            artifact_path.write_text(
                json.dumps(result.artifact_payload, indent=2, sort_keys=True) + "\n",
                encoding="utf-8",
            )

        summary_by_asset[asset.value] = {
            "verdict": result.verdict,
            "marker": result.marker,
            "unique_conditions": result.dataset.unique_conditions,
            "selected_checkpoint": result.selected_checkpoint,
            "selected_model_family": result.selected_model_family,
            "selected_regularization": result.selected_regularization,
            "failed_gates": list(result.failed_gates),
            "checkpoint_dev_diagnostics": list(result.checkpoint_dev_diagnostics),
            "report_path": str(report_path),
            "artifact_path": None if artifact_path is None else str(artifact_path),
            "artifact_checksum": (
                None
                if result.artifact_payload is None
                else result.artifact_payload.get("artifact_checksum")
            ),
            "winner_metrics": (
                None if result.winner_metrics is None else result.winner_metrics.as_dict()
            ),
        }
    return {
        "status": "FIVE_MINUTE_TRAINING_COMPLETED",
        "db_path": str(db_path),
        "code_sha": code_sha,
        "schema_version": schema_version,
        "checkpoint_targets": list(checkpoint_targets),
        "assets": summary_by_asset,
        "artifact_status": "RESEARCH_ONLY",
        "execution_permission": "NONE",
        "real_order_submission": False,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--db",
        type=Path,
        default=Path("runtime/data/directional_corpus.sqlite3"),
        help="Path to directional_corpus.sqlite3",
    )
    parser.add_argument(
        "--asset",
        default="ALL",
        choices=("ALL", "BTC", "ETH", "SOL", "XRP"),
        help="Target 5m asset bucket or ALL",
    )
    parser.add_argument(
        "--schema-version",
        default=DIRECTIONAL_FEATURE_SCHEMA_V2,
        help="Feature schema version to train on",
    )
    parser.add_argument(
        "--min-net-edge",
        type=float,
        default=DEFAULT_MIN_NET_EDGE,
        help="Minimum net edge after uncertainty buffer for trade selection",
    )
    parser.add_argument(
        "--uncertainty-buffer",
        type=float,
        default=DEFAULT_UNCERTAINTY_BUFFER,
        help="Conservative uncertainty buffer subtracted from edge",
    )
    parser.add_argument(
        "--minimum-final-conditions",
        type=int,
        default=MINIMUM_FINAL_HOLDOUT_CONDITIONS,
        help="Minimum unique conditions required in the final chronological holdout",
    )
    parser.add_argument(
        "--checkpoints",
        default=None,
        help="Optional comma-separated subset of checkpoints (default: 120,90,60,45,30)",
    )
    parser.add_argument(
        "--artifact-dir",
        type=Path,
        default=Path("runtime/model_artifacts"),
        help="Directory to write SHA-256 verified JSON model artifacts",
    )
    parser.add_argument(
        "--report-dir",
        type=Path,
        default=Path("runtime/reports"),
        help="Directory to write per-asset Markdown 3-way benchmark reports",
    )
    parser.add_argument(
        "--code-sha",
        default=None,
        help="Optional git SHA override for dataset fingerprinting",
    )
    args = parser.parse_args()
    summary = run_cli(
        db_path=args.db,
        asset_arg=args.asset,
        schema_version=args.schema_version,
        min_net_edge=args.min_net_edge,
        uncertainty_buffer=args.uncertainty_buffer,
        minimum_final_conditions=args.minimum_final_conditions,
        artifact_dir=args.artifact_dir,
        report_dir=args.report_dir,
        code_sha=_resolve_code_sha(args.code_sha),
        checkpoint_targets=_parse_checkpoints(args.checkpoints),
    )
    print(json.dumps(summary, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
