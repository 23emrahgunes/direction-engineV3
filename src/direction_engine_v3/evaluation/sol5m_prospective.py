"""SOL-5m prospective economic evidence evaluation.

This module reads only the forward-looking prospective evidence table.  It
does not retrain, recalibrate, promote a model, or enable PAPER/LIVE execution.
"""

from __future__ import annotations

import json
import math
import sqlite3
from dataclasses import dataclass
from pathlib import Path

from direction_engine_v3.storage.directional_corpus import (
    SOL5M_PROSPECTIVE_EVIDENCE_SCHEMA_VERSION,
    SOL5M_PROSPECTIVE_MINIMUM_LABELED_CONDITIONS,
    SOL5M_PROSPECTIVE_MINIMUM_PRICING_COVERAGE,
)


@dataclass(frozen=True, slots=True)
class Sol5mProspectiveResult:
    marker: str
    condition_count: int
    labeled_unique_conditions: int
    priced_labeled_conditions: int
    pricing_coverage: float
    brier: float | None
    log_loss: float | None
    ece: float | None
    after_cost_ev: float | None
    replay_pnl: float | None
    maximum_drawdown: float | None
    failed_gates: tuple[str, ...]
    predicted_labeled_conditions: int = 0
    edge_filtered_trade_count: int = 0
    edge_filtered_after_cost_ev: float | None = None
    edge_filtered_replay_pnl: float | None = None

    def as_dict(self) -> dict[str, object]:
        return {
            "marker": self.marker,
            "schema_version": SOL5M_PROSPECTIVE_EVIDENCE_SCHEMA_VERSION,
            "condition_count": self.condition_count,
            "labeled_unique_conditions": self.labeled_unique_conditions,
            "priced_labeled_conditions": self.priced_labeled_conditions,
            "predicted_labeled_conditions": self.predicted_labeled_conditions,
            "pricing_coverage": self.pricing_coverage,
            "brier": self.brier,
            "log_loss": self.log_loss,
            "ece": self.ece,
            "after_cost_ev": self.after_cost_ev,
            "replay_pnl": self.replay_pnl,
            "maximum_drawdown": self.maximum_drawdown,
            "edge_filtered_trade_count": self.edge_filtered_trade_count,
            "edge_filtered_after_cost_ev": self.edge_filtered_after_cost_ev,
            "edge_filtered_replay_pnl": self.edge_filtered_replay_pnl,
            "failed_gates": list(self.failed_gates),
            "training_started": False,
            "model_promotion_changed": False,
            "paper_execution_permission_changed": False,
            "real_order_submission": False,
        }


def run_sol5m_prospective_evaluation(
    db_path: Path,
    *,
    min_net_edge: float = 0.03,
    uncertainty_buffer: float = 0.01,
) -> Sol5mProspectiveResult:
    rows = _prospective_rows(db_path)
    labeled = [row for row in rows if row["outcome_up"] is not None]
    unique_labeled = {str(row["condition_id"]) for row in labeled}
    predicted_labeled = [
        row for row in labeled if row["calibrated_probability"] is not None
    ]
    priced = [
        row
        for row in predicted_labeled
        if row["selected_side_executable_cost"] is not None
    ]
    pricing_coverage = len(priced) / len(labeled) if labeled else 0.0
    failed: list[str] = []
    if len(unique_labeled) < SOL5M_PROSPECTIVE_MINIMUM_LABELED_CONDITIONS:
        failed.append("COLLECTING_MINIMUM_LABELED_CONDITIONS")
    if pricing_coverage < SOL5M_PROSPECTIVE_MINIMUM_PRICING_COVERAGE:
        failed.append("INSUFFICIENT_PRICING_COVERAGE")
    if failed or not predicted_labeled:
        if not predicted_labeled and "NO_PREDICTED_LABELED_CONDITIONS" not in failed:
            failed.append("NO_PREDICTED_LABELED_CONDITIONS")
        marker = (
            "SOL5M_PROSPECTIVE_PRICING_BLOCKED"
            if failed == ["INSUFFICIENT_PRICING_COVERAGE"]
            else "SOL5M_PROSPECTIVE_EVIDENCE_COLLECTING"
        )
        return Sol5mProspectiveResult(
            marker=marker,
            condition_count=len({str(row["condition_id"]) for row in rows}),
            labeled_unique_conditions=len(unique_labeled),
            priced_labeled_conditions=len(priced),
            pricing_coverage=pricing_coverage,
            brier=None,
            log_loss=None,
            ece=None,
            after_cost_ev=None,
            replay_pnl=None,
            maximum_drawdown=None,
            failed_gates=tuple(failed),
            predicted_labeled_conditions=len(predicted_labeled),
        )
    probabilities = [_as_float(row["calibrated_probability"]) for row in predicted_labeled]
    labels = [1.0 if row["outcome_up"] else 0.0 for row in predicted_labeled]
    pnls: list[float] = []
    evs: list[float] = []
    filtered_pnls: list[float] = []
    for row in priced:
        probability = _as_float(row["calibrated_probability"])
        predicted_side = str(row["predicted_side"])
        cost = _as_float(row["selected_side_executable_cost"])
        selected_up = predicted_side == "UP"
        selected_probability = probability if selected_up else 1.0 - probability
        evs.append(selected_probability - cost)
        won = bool(row["outcome_up"]) is selected_up
        pnls.append((1.0 - cost) if won else -cost)
        # Two-sided edge-filtered replay when both UP and DOWN costs exist
        up_cost = _optional_prob(row.get("up_executable_cost"))
        down_cost = _optional_prob(row.get("down_executable_cost"))
        if up_cost is not None and down_cost is not None:
            up_edge = probability - up_cost - uncertainty_buffer
            down_edge = (1.0 - probability) - down_cost - uncertainty_buffer
            choose_up = up_edge >= down_edge
            best_edge = up_edge if choose_up else down_edge
            chosen_cost = up_cost if choose_up else down_cost
            if best_edge >= min_net_edge:
                chosen_won = bool(row["outcome_up"]) is choose_up
                filtered_pnls.append((1.0 - chosen_cost) if chosen_won else -chosen_cost)
    return Sol5mProspectiveResult(
        marker="SOL5M_PROSPECTIVE_EVIDENCE_READY_FOR_GO_NO_GO",
        condition_count=len({str(row["condition_id"]) for row in rows}),
        labeled_unique_conditions=len(unique_labeled),
        priced_labeled_conditions=len(priced),
        pricing_coverage=pricing_coverage,
        brier=sum((p - y) ** 2 for p, y in zip(probabilities, labels, strict=True))
        / len(labels),
        log_loss=sum(_log_loss(p, y) for p, y in zip(probabilities, labels, strict=True))
        / len(labels),
        ece=_ece(probabilities, labels),
        after_cost_ev=sum(evs) / len(evs),
        replay_pnl=sum(pnls),
        maximum_drawdown=_maximum_drawdown(pnls),
        failed_gates=(),
        predicted_labeled_conditions=len(predicted_labeled),
        edge_filtered_trade_count=len(filtered_pnls),
        edge_filtered_after_cost_ev=(
            sum(filtered_pnls) / len(filtered_pnls) if filtered_pnls else None
        ),
        edge_filtered_replay_pnl=sum(filtered_pnls) if filtered_pnls else None,
    )


def _prospective_rows(db_path: Path) -> list[dict[str, object]]:
    if not db_path.exists():
        raise FileNotFoundError(str(db_path))
    uri = f"file:{db_path.resolve().as_posix()}?mode=ro"
    with sqlite3.connect(uri, uri=True) as connection:
        connection.row_factory = sqlite3.Row
        try:
            rows = connection.execute(
                """
                SELECT condition_id,predicted_side,calibrated_probability,
                       selected_side_executable_cost,up_executable_cost,
                       down_executable_cost,payload_json,outcome_json
                FROM sol5m_prospective_evidence
                WHERE evidence_schema_version=?
                ORDER BY observed_at ASC, condition_id ASC
                """,
                (SOL5M_PROSPECTIVE_EVIDENCE_SCHEMA_VERSION,),
            ).fetchall()
        except sqlite3.OperationalError:
            return []
    result: list[dict[str, object]] = []
    for row in rows:
        outcome = _json_object(row["outcome_json"])
        payload = _json_object(row["payload_json"])
        outcome_up = outcome.get("outcome_up")
        up_cost = row["up_executable_cost"]
        down_cost = row["down_executable_cost"]
        selected_cost = row["selected_side_executable_cost"]
        diagnostics = payload.get("pricing_diagnostics")
        up_diag = diagnostics.get("up") if isinstance(diagnostics, dict) else None
        down_diag = diagnostics.get("down") if isinstance(diagnostics, dict) else None
        up_ff = _optional_fill_fraction(
            up_diag.get("fill_fraction") if isinstance(up_diag, dict) else None
        )
        down_ff = _optional_fill_fraction(
            down_diag.get("fill_fraction") if isinstance(down_diag, dict) else None
        )
        up_full = up_ff is not None and 1.0 - 1e-9 <= up_ff <= 1.0 + 1e-9
        down_full = down_ff is not None and 1.0 - 1e-9 <= down_ff <= 1.0 + 1e-9
        if not up_full:
            up_cost = None
            if row["predicted_side"] == "UP":
                selected_cost = None
        if not down_full:
            down_cost = None
            if row["predicted_side"] == "DOWN":
                selected_cost = None
        result.append(
            {
                "condition_id": row["condition_id"],
                "predicted_side": row["predicted_side"],
                "calibrated_probability": row["calibrated_probability"],
                "selected_side_executable_cost": selected_cost,
                "up_executable_cost": up_cost,
                "down_executable_cost": down_cost,
                "outcome_up": outcome_up if isinstance(outcome_up, bool) else None,
            }
        )
    return result


def _optional_fill_fraction(value: object) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        numeric = float(str(value))
    except (TypeError, ValueError):
        return None
    return numeric if math.isfinite(numeric) else None


def _optional_prob(value: object) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        numeric = float(str(value))
    except (TypeError, ValueError):
        return None
    return numeric if math.isfinite(numeric) and 0.0 < numeric < 1.0 else None


def _json_object(raw: object) -> dict[str, object]:
    if not isinstance(raw, str) or not raw:
        return {}
    parsed = json.loads(raw)
    return parsed if isinstance(parsed, dict) else {}


def _as_float(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (float, int)):
        raise TypeError("expected finite numeric value")
    result = float(value)
    if not math.isfinite(result):
        raise ValueError("expected finite numeric value")
    return result


def _log_loss(probability: float, label: float) -> float:
    clipped = min(1.0 - 1e-12, max(1e-12, probability))
    return -(label * math.log(clipped) + (1.0 - label) * math.log(1.0 - clipped))


def _ece(probabilities: list[float], labels: list[float]) -> float:
    total = len(probabilities)
    result = 0.0
    for index in range(10):
        lower = index / 10
        upper = (index + 1) / 10
        members = [
            (probability, label)
            for probability, label in zip(probabilities, labels, strict=True)
            if lower <= probability < upper or (index == 9 and probability == 1.0)
        ]
        if members:
            confidence = sum(item[0] for item in members) / len(members)
            observed = sum(item[1] for item in members) / len(members)
            result += len(members) / total * abs(confidence - observed)
    return result


def _maximum_drawdown(pnls: list[float]) -> float:
    equity = 0.0
    peak = 0.0
    maximum = 0.0
    for pnl in pnls:
        equity += pnl
        peak = max(peak, equity)
        maximum = max(maximum, peak - equity)
    return maximum
