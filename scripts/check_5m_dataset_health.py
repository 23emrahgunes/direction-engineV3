"""Read-only 5m directional checkpoint dataset health & pricing coverage audit.

Inspects directional_checkpoint_observations for BTC, ETH, SOL, and XRP 5m
markets without mutating SQLite state or enabling execution.
"""

from __future__ import annotations

import argparse
import json
import math
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from direction_engine_v3.domain import Asset, Horizon
from direction_engine_v3.storage.directional_corpus import (
    CHECKPOINT_TARGETS_SECONDS_V2,
    FEATURE_SCHEMA_VERSION_V2,
)


def inspect_5m_dataset(db_path: Path, *, schema_version: str | None = None) -> dict[str, object]:
    """Return a read-only quality report for all four 5m crypto buckets."""

    if not db_path.exists():
        raise FileNotFoundError(str(db_path))
    uri = f"file:{db_path.resolve().as_posix()}?mode=ro"
    with sqlite3.connect(uri, uri=True) as connection:
        connection.row_factory = sqlite3.Row
        clauses = ["horizon=?"]
        params: list[object] = [Horizon.FIVE_MINUTES.value]
        if schema_version:
            clauses.append("feature_schema_version=?")
            params.append(schema_version)
        where = " AND ".join(clauses)
        try:
            rows = connection.execute(
                f"""
                SELECT checkpoint_id,asset,condition_id,checkpoint_target_tte_seconds,
                       feature_schema_version,observed_at,actual_tte_seconds,
                       payload_json,outcome_json
                FROM directional_checkpoint_observations
                WHERE {where}
                ORDER BY observed_at ASC
                """,
                tuple(params),
            ).fetchall()
        except sqlite3.OperationalError:
            rows = []

    by_asset: dict[str, dict[str, object]] = {}
    for asset in Asset:
        asset_rows = [row for row in rows if str(row["asset"]) == asset.value]
        by_asset[asset.value] = _summarize_asset(asset_rows)
    total_rows = len(rows)
    total_both_priced = sum(int(item["both_sides_priced_rows"]) for item in by_asset.values())  # type: ignore[call-overload]
    return {
        "status": "FIVE_MINUTE_DATASET_HEALTH_REPORT",
        "db_path": str(db_path),
        "schema_filter": schema_version,
        "recommended_schema_version": FEATURE_SCHEMA_VERSION_V2,
        "checkpoint_targets_seconds": list(CHECKPOINT_TARGETS_SECONDS_V2),
        "total_5m_rows": total_rows,
        "total_both_sides_priced_rows": total_both_priced,
        "overall_pricing_coverage": (total_both_priced / total_rows) if total_rows else 0.0,
        "assets": by_asset,
        "real_order_submission": False,
    }


def _summarize_asset(rows: list[sqlite3.Row]) -> dict[str, object]:
    unique_conditions = {str(row["condition_id"]) for row in rows}
    labeled_conditions: dict[str, bool] = {}
    target_counts: dict[str, int] = {str(target): 0 for target in CHECKPOINT_TARGETS_SECONDS_V2}
    schema_counts: dict[str, int] = {}
    both_priced = 0
    implied_mid_present = 0
    feature_values: dict[str, list[float]] = {}
    future_violations = 0
    non_finite_values = 0
    invalid_timestamps = 0
    for row in rows:
        target_key = str(row["checkpoint_target_tte_seconds"])
        target_counts[target_key] = target_counts.get(target_key, 0) + 1
        schema_key = str(row["feature_schema_version"])
        schema_counts[schema_key] = schema_counts.get(schema_key, 0) + 1
        payload = _safe_json(row["payload_json"])
        outcome = _safe_json(row["outcome_json"])
        outcome_up = outcome.get("outcome_up")
        if isinstance(outcome_up, bool):
            labeled_conditions[str(row["condition_id"])] = outcome_up
        valuation = payload.get("valuation_pricing")
        if isinstance(valuation, dict):
            if (
                valuation.get("up_all_in_cost") is not None
                and valuation.get("down_all_in_cost") is not None
            ):
                both_priced += 1
            if valuation.get("implied_p_up_mid") is not None:
                implied_mid_present += 1
        fvec = payload.get("feature_vector")
        if isinstance(fvec, dict) and isinstance(fvec.get("features"), list):
            gen_dt = _parse_utc(fvec.get("generated_at"))
            for item in fvec["features"]:
                if not isinstance(item, dict):
                    non_finite_values += 1
                    continue
                name = str(item.get("name") or "")
                raw_val = item.get("value")
                src_dt = _parse_utc(item.get("source_ts"))
                if src_dt is None:
                    invalid_timestamps += 1
                elif gen_dt is not None and src_dt > gen_dt:
                    future_violations += 1
                try:
                    numeric = float(str(raw_val))
                except (TypeError, ValueError):
                    non_finite_values += 1
                    continue
                if math.isfinite(numeric):
                    feature_values.setdefault(name, []).append(numeric)
                else:
                    non_finite_values += 1
    up_count = sum(1 for val in labeled_conditions.values() if val)
    down_count = len(labeled_conditions) - up_count
    zero_variance = sorted(
        name
        for name, values in feature_values.items()
        if len(values) >= 2 and min(values) == max(values)
    )
    row_count = len(rows)
    return {
        "row_count": row_count,
        "unique_conditions": len(unique_conditions),
        "labeled_unique_conditions": len(labeled_conditions),
        "up_conditions": up_count,
        "down_conditions": down_count,
        "both_sides_priced_rows": both_priced,
        "pricing_coverage": (both_priced / row_count) if row_count else 0.0,
        "implied_mid_coverage": (implied_mid_present / row_count) if row_count else 0.0,
        "checkpoint_target_counts": target_counts,
        "schema_counts": schema_counts,
        "observed_feature_count": len(feature_values),
        "zero_variance_features": zero_variance,
        "non_finite_feature_values": non_finite_values,
        "invalid_feature_timestamps": invalid_timestamps,
        "future_timestamp_violations": future_violations,
    }


def _parse_utc(raw: object) -> datetime | None:
    if not isinstance(raw, str) or not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def _safe_json(raw: object) -> dict[str, object]:
    if not isinstance(raw, str) or not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--db",
        type=Path,
        default=Path("runtime/data/directional_corpus.sqlite3"),
        help="Path to directional_corpus.sqlite3",
    )
    parser.add_argument(
        "--schema-version",
        default=None,
        help=f"Optional feature_schema_version filter (e.g. {FEATURE_SCHEMA_VERSION_V2})",
    )
    args = parser.parse_args()
    report = inspect_5m_dataset(args.db, schema_version=args.schema_version)
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
