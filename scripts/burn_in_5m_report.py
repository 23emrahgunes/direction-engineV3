"""Read-only 4-asset 5m burn-in validation and Go/No-Go report CLI.

Audits directional_corpus.sqlite3, paper.sqlite3, *_5m_v2_artifact.json, and
promotions.json in read-only mode, writes five_min_burn_in_report.{json,md},
and prints a JSON summary. Never mutates state or enables LIVE execution.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from direction_engine_v3.evaluation import (
    FiveMinBurnInPolicy,
    render_5m_burn_in_markdown,
    run_5m_burn_in_audit,
)


def run_cli(
    *,
    data_dir: Path,
    artifact_dir: Path,
    promotion_store_path: Path | None,
    report_dir: Path,
    policy: FiveMinBurnInPolicy,
) -> dict[str, object]:
    report_dir.mkdir(parents=True, exist_ok=True)
    report = run_5m_burn_in_audit(
        data_dir=data_dir,
        artifact_dir=artifact_dir,
        promotion_store_path=promotion_store_path,
        policy=policy,
    )
    payload = report.as_dict()
    json_path = report_dir / "five_min_burn_in_report.json"
    md_path = report_dir / "five_min_burn_in_report.md"
    json_path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    md_path.write_text(render_5m_burn_in_markdown(report), encoding="utf-8")
    return {
        "status": "FIVE_MINUTE_BURN_IN_REPORT_WRITTEN",
        "json_report_path": str(json_path),
        "markdown_report_path": str(md_path),
        "overall_verdict": report.overall_verdict,
        "ready_assets": list(report.ready_assets),
        "accumulating_assets": list(report.accumulating_assets),
        "no_go_assets": list(report.no_go_assets),
        "real_order_submission": False,
        "report": payload,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=Path(os.environ.get("RUNTIME_DATA_DIR", "runtime/data")),
        help="Runtime data directory containing directional_corpus.sqlite3 and paper.sqlite3",
    )
    parser.add_argument(
        "--artifact-dir",
        type=Path,
        default=Path(os.environ.get("RUNTIME_MODEL_ARTIFACT_DIR", "runtime/model_artifacts")),
        help="Directory containing *_5m_v2_artifact.json files",
    )
    parser.add_argument(
        "--promotion-store",
        type=Path,
        default=None,
        help="Optional path to promotions.json (defaults to <artifact-dir>/promotions.json)",
    )
    parser.add_argument(
        "--report-dir",
        type=Path,
        default=Path(os.environ.get("RUNTIME_REPORT_DIR", "runtime/reports")),
        help="Output directory for five_min_burn_in_report.{json,md}",
    )
    parser.add_argument("--min-labeled-conditions", type=int, default=30)
    parser.add_argument("--min-pricing-coverage", type=float, default=0.80)
    parser.add_argument("--min-burn-in-trades", type=int, default=20)
    parser.add_argument("--max-drawdown-usdc", type=float, default=6.0)
    parser.add_argument("--max-realized-brier", type=float, default=0.25)
    args = parser.parse_args()
    policy = FiveMinBurnInPolicy(
        minimum_labeled_conditions=args.min_labeled_conditions,
        minimum_pricing_coverage=args.min_pricing_coverage,
        minimum_burn_in_trades=args.min_burn_in_trades,
        maximum_drawdown_usdc=args.max_drawdown_usdc,
        maximum_realized_brier=args.max_realized_brier,
    )
    summary = run_cli(
        data_dir=args.data_dir,
        artifact_dir=args.artifact_dir,
        promotion_store_path=args.promotion_store,
        report_dir=args.report_dir,
        policy=policy,
    )
    print(json.dumps(summary, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
