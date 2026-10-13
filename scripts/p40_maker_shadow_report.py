"""Read-only P4.0 maker/inventory shadow simulator report."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from direction_engine_v3.app.dashboard import build_structural_maker_shadow_opportunities


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=None)
    parser.add_argument("--limit", type=int, default=100)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()

    if args.data_dir is not None:
        os.environ["RUNTIME_DATA_DIR"] = str(args.data_dir)
    payload = build_structural_maker_shadow_opportunities(limit=str(args.limit))
    summary = payload.get("summary", {})
    if args.json:
        print(json.dumps(payload, indent=2, sort_keys=True))
        return
    print("# P4.0 Maker / Inventory Shadow Report")
    print(f"status: {payload.get('status')}")
    print(f"marker: {summary.get('marker', 'P4_0_MAKER_SHADOW_BLOCKED')}")
    print(f"total_simulated_quotes: {summary.get('total_simulated_quotes', 0)}")
    print(f"candidate_count: {summary.get('candidate_count', 0)}")
    print(f"watchlist_count: {summary.get('watchlist_count', 0)}")
    print(f"abstain_count: {summary.get('abstain_count', 0)}")
    print(f"best_expected_maker_edge: {summary.get('best_expected_maker_edge')}")
    print(f"worst_one_leg_loss_estimate: {summary.get('worst_one_leg_loss_estimate')}")
    print(f"paper_canary_justified: {summary.get('paper_canary_justified', False)}")
    print("reason_counts:")
    for reason, count in dict(summary.get("reason_counts", {})).items():
        print(f"- {reason}: {count}")
    print("top_opportunities:")
    for row in payload.get("opportunities", [])[:10]:
        if not isinstance(row, dict):
            continue
        print(
            "- "
            f"{row.get('observed_at')} {row.get('asset')} {row.get('horizon')} "
            f"{row.get('status')} {row.get('reason')} "
            f"edge={row.get('expected_maker_edge')} "
            f"one_leg_loss={row.get('max_simulated_one_leg_loss')}"
        )


if __name__ == "__main__":
    main()
