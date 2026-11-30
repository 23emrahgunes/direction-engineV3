"""SQLite-backed append-only PAPER execution audit repository."""

import json
import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from enum import Enum
from pathlib import Path

from direction_engine_v3.config import PAPER_INITIAL_EQUITY_USDC
from direction_engine_v3.domain._validation import require_decimal, require_text, require_utc


@dataclass(frozen=True, slots=True)
class StoredExecution:
    idempotency_key: str
    plan_id: str
    payload: Mapping[str, object]
    recorded_at: datetime


@dataclass(frozen=True, slots=True)
class PaperTradeSnapshot:
    trade_id: str
    decision_id: str
    strategy: str
    asset: str
    horizon: str
    condition_id: str
    side: str
    status: str
    label: str
    payload: Mapping[str, object]
    observed_at: datetime


@dataclass(frozen=True, slots=True)
class PaperAbstainRecord:
    abstain_id: str
    strategy: str
    asset: str
    horizon: str
    condition_id: str
    reason: str
    payload: Mapping[str, object]
    observed_at: datetime


@dataclass(frozen=True, slots=True)
class PaperTradeSettlement:
    settlement_id: str
    trade_id: str
    condition_id: str
    official_winning_side: str
    selected_side: str
    settlement_source_kind: str
    settlement_source: str
    official_resolved_at: datetime | None
    official_resolution_observed_at: datetime
    settled_at: datetime
    filled_shares: Decimal
    cost_basis_usdc: Decimal
    payout_usdc: Decimal
    realized_paper_pnl: Decimal
    win_loss: str
    evidence_hash: str
    payload: Mapping[str, object]


@dataclass(frozen=True, slots=True)
class PaperTradeIdentityOverlay:
    condition_id: str
    status: str
    market_id: str | None
    asset: str
    horizon: str
    window_start: datetime | None
    window_end: datetime | None
    outcome_tokens: Mapping[str, object]
    source_kind: str
    source: str
    retrieved_at: datetime
    verified_at: datetime
    evidence_hash: str
    blocker_reason: str | None
    payload: Mapping[str, object]


@dataclass(frozen=True, slots=True)
class PaperSettlementConditionAttempt:
    condition_id: str
    state: str
    last_attempt_at: datetime | None
    next_attempt_at: datetime | None
    attempt_count: int
    last_reason: str | None
    last_error: str | None
    last_successful_settlement_at: datetime | None
    payload: Mapping[str, object]


@dataclass(frozen=True, slots=True)
class PaperCorpusLabelTask:
    condition_id: str
    evidence_hash: str
    state: str
    last_attempt_at: datetime | None
    next_attempt_at: datetime | None
    attempt_count: int
    last_reason: str | None
    payload: Mapping[str, object]


@dataclass(frozen=True, slots=True)
class PaperRunMetadata:
    paper_run_id: str
    initial_equity_usdc: Decimal
    started_at: datetime
    archive_path: str | None
    payload: Mapping[str, object]


class SQLitePaperRepository:
    """Durable idempotency and immutable audit events; never stores credentials."""

    def __init__(self, path: Path) -> None:
        self._path = path

    def initialize(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(self._path) as connection:
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS paper_executions (
                    idempotency_key TEXT PRIMARY KEY,
                    plan_id TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    recorded_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS audit_events (
                    event_id TEXT PRIMARY KEY,
                    reference_id TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    occurred_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS paper_trade_snapshots (
                    trade_id TEXT PRIMARY KEY,
                    decision_id TEXT NOT NULL,
                    strategy TEXT NOT NULL,
                    asset TEXT NOT NULL,
                    horizon TEXT NOT NULL,
                    condition_id TEXT NOT NULL,
                    side TEXT NOT NULL,
                    status TEXT NOT NULL,
                    label TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    observed_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS paper_abstains (
                    abstain_id TEXT PRIMARY KEY,
                    strategy TEXT NOT NULL,
                    asset TEXT NOT NULL,
                    horizon TEXT NOT NULL,
                    condition_id TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    observed_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS paper_trade_settlements (
                    settlement_id TEXT PRIMARY KEY,
                    trade_id TEXT NOT NULL UNIQUE,
                    condition_id TEXT NOT NULL,
                    official_winning_side TEXT NOT NULL,
                    selected_side TEXT NOT NULL,
                    settlement_source_kind TEXT NOT NULL,
                    settlement_source TEXT NOT NULL,
                    official_resolved_at TEXT,
                    official_resolution_observed_at TEXT NOT NULL,
                    settled_at TEXT NOT NULL,
                    filled_shares TEXT NOT NULL,
                    cost_basis_usdc TEXT NOT NULL,
                    payout_usdc TEXT NOT NULL,
                    realized_paper_pnl TEXT NOT NULL,
                    win_loss TEXT NOT NULL,
                    evidence_hash TEXT NOT NULL,
                    payload_json TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS paper_trade_identity_overlays (
                    condition_id TEXT PRIMARY KEY,
                    status TEXT NOT NULL,
                    market_id TEXT,
                    asset TEXT NOT NULL,
                    horizon TEXT NOT NULL,
                    window_start TEXT,
                    window_end TEXT,
                    outcome_tokens_json TEXT NOT NULL,
                    source_kind TEXT NOT NULL,
                    source TEXT NOT NULL,
                    retrieved_at TEXT NOT NULL,
                    verified_at TEXT NOT NULL,
                    evidence_hash TEXT NOT NULL,
                    blocker_reason TEXT,
                    payload_json TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS paper_settlement_condition_attempts (
                    condition_id TEXT PRIMARY KEY,
                    state TEXT NOT NULL,
                    last_attempt_at TEXT,
                    next_attempt_at TEXT,
                    attempt_count INTEGER NOT NULL DEFAULT 0,
                    last_reason TEXT,
                    last_error TEXT,
                    last_successful_settlement_at TEXT,
                    payload_json TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS paper_corpus_label_tasks (
                    condition_id TEXT NOT NULL,
                    evidence_hash TEXT NOT NULL,
                    state TEXT NOT NULL,
                    last_attempt_at TEXT,
                    next_attempt_at TEXT,
                    attempt_count INTEGER NOT NULL DEFAULT 0,
                    last_reason TEXT,
                    payload_json TEXT NOT NULL,
                    PRIMARY KEY(condition_id,evidence_hash)
                );
                CREATE TABLE IF NOT EXISTS paper_run_metadata (
                    paper_run_id TEXT PRIMARY KEY,
                    initial_equity_usdc TEXT NOT NULL,
                    started_at TEXT NOT NULL,
                    archive_path TEXT,
                    payload_json TEXT NOT NULL
                );
                """
            )
            _migrate_paper_trade_settlements(connection)
            _migrate_paper_trade_snapshots(connection)

    def save_run_metadata_once(
        self,
        *,
        paper_run_id: str,
        initial_equity_usdc: Decimal,
        started_at: datetime,
        archive_path: str | None,
        payload: Mapping[str, object],
    ) -> PaperRunMetadata:
        require_text("paper_run_id", paper_run_id)
        require_decimal("initial_equity_usdc", initial_equity_usdc, minimum=Decimal("0"))
        require_utc("started_at", started_at)
        encoded = json.dumps(
            _jsonable(
                dict(payload)
                | {
                    "paper_run_id": paper_run_id,
                    "initial_equity_usdc": str(initial_equity_usdc),
                    "archive_path": archive_path,
                }
            ),
            sort_keys=True,
            separators=(",", ":"),
        )
        with sqlite3.connect(self._path) as connection:
            existing = connection.execute(
                "SELECT paper_run_id,initial_equity_usdc,started_at,archive_path,payload_json "
                "FROM paper_run_metadata ORDER BY started_at DESC LIMIT 1"
            ).fetchone()
            if existing is not None and str(existing[0]) != paper_run_id:
                raise RuntimeError("paper run metadata already exists for a different run")
            connection.execute(
                "INSERT OR IGNORE INTO paper_run_metadata VALUES (?,?,?,?,?)",
                (
                    paper_run_id,
                    str(initial_equity_usdc),
                    started_at.isoformat(),
                    archive_path,
                    encoded,
                ),
            )
        stored = self.run_metadata()
        if stored is None:
            raise RuntimeError("paper run metadata was not durably recorded")
        return stored

    def run_metadata(self) -> PaperRunMetadata | None:
        if not self._path.exists():
            return None
        with sqlite3.connect(self._path) as connection:
            try:
                row = connection.execute(
                    "SELECT paper_run_id,initial_equity_usdc,started_at,archive_path,payload_json "
                    "FROM paper_run_metadata ORDER BY started_at DESC LIMIT 1"
                ).fetchone()
            except sqlite3.OperationalError:
                return None
        return None if row is None else _run_metadata_from_row(row)

    def paper_initial_equity(self) -> Decimal:
        metadata = self.run_metadata()
        if metadata is not None:
            return metadata.initial_equity_usdc
        return Decimal(PAPER_INITIAL_EQUITY_USDC)

    def paper_run_id(self) -> str | None:
        metadata = self.run_metadata()
        return None if metadata is None else metadata.paper_run_id

    def paper_table_counts(self) -> dict[str, int]:
        tables = (
            "paper_executions",
            "paper_trade_snapshots",
            "paper_trade_settlements",
            "paper_settlement_condition_attempts",
            "paper_trade_identity_overlays",
            "paper_corpus_label_tasks",
            "paper_abstains",
        )
        with sqlite3.connect(self._path) as connection:
            return {
                table: int(connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
                for table in tables
            }

    def get(self, idempotency_key: str) -> StoredExecution | None:
        require_text("idempotency_key", idempotency_key)
        with sqlite3.connect(self._path) as connection:
            row = connection.execute(
                "SELECT plan_id,payload_json,recorded_at FROM paper_executions "
                "WHERE idempotency_key=?",
                (idempotency_key,),
            ).fetchone()
        if row is None:
            return None
        payload = json.loads(row[1])
        if not isinstance(payload, dict):
            raise RuntimeError("stored execution payload is not an object")
        return StoredExecution(idempotency_key, row[0], payload, datetime.fromisoformat(row[2]))

    def save_once(
        self,
        *,
        idempotency_key: str,
        plan_id: str,
        payload: Mapping[str, object],
        recorded_at: datetime,
    ) -> StoredExecution:
        require_text("idempotency_key", idempotency_key)
        require_text("plan_id", plan_id)
        require_utc("recorded_at", recorded_at)
        encoded_payload = dict(payload)
        if (paper_run_id := self.paper_run_id()) is not None:
            encoded_payload.setdefault("paper_run_id", paper_run_id)
        encoded = json.dumps(_jsonable(encoded_payload), sort_keys=True, separators=(",", ":"))
        with sqlite3.connect(self._path) as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                "INSERT OR IGNORE INTO paper_executions VALUES (?,?,?,?)",
                (idempotency_key, plan_id, encoded, recorded_at.isoformat()),
            )
            connection.execute(
                "INSERT OR IGNORE INTO audit_events VALUES (?,?,?,?,?)",
                (
                    f"paper:{idempotency_key}",
                    plan_id,
                    "PAPER_EXECUTION",
                    encoded,
                    recorded_at.isoformat(),
                ),
            )
        stored = self.get(idempotency_key)
        if stored is None:
            raise RuntimeError("execution was not durably recorded")
        return stored

    def audit_count(self, reference_id: str) -> int:
        require_text("reference_id", reference_id)
        with sqlite3.connect(self._path) as connection:
            row = connection.execute(
                "SELECT COUNT(*) FROM audit_events WHERE reference_id=?", (reference_id,)
            ).fetchone()
        return int(row[0]) if row is not None else 0

    def save_trade_snapshot(
        self,
        *,
        trade_id: str,
        decision_id: str,
        strategy: str,
        asset: str,
        horizon: str,
        condition_id: str,
        side: str,
        status: str,
        payload: Mapping[str, object],
        observed_at: datetime,
        decision_at: datetime | None = None,
        submitted_at: datetime | None = None,
        filled_at: datetime | None = None,
    ) -> PaperTradeSnapshot:
        require_text("trade_id", trade_id)
        require_text("decision_id", decision_id)
        require_text("strategy", strategy)
        require_text("asset", asset)
        require_text("horizon", horizon)
        require_text("condition_id", condition_id)
        require_text("side", side)
        require_text("status", status)
        require_utc("observed_at", observed_at)
        for ts_name, ts_val in (
            ("decision_at", decision_at),
            ("submitted_at", submitted_at),
            ("filled_at", filled_at),
        ):
            if ts_val is not None:
                require_utc(ts_name, ts_val)
        label = "PAPER / SHADOW — NO REAL ORDER"
        encoded_payload = dict(payload)
        if (paper_run_id := self.paper_run_id()) is not None:
            encoded_payload.setdefault("paper_run_id", paper_run_id)
        if decision_at is not None:
            encoded_payload.setdefault("decision_at", decision_at.isoformat())
        if submitted_at is not None:
            encoded_payload.setdefault("submitted_at", submitted_at.isoformat())
        if filled_at is not None:
            encoded_payload.setdefault("filled_at", filled_at.isoformat())
        encoded = json.dumps(_jsonable(encoded_payload), sort_keys=True, separators=(",", ":"))
        with sqlite3.connect(self._path) as connection:
            connection.execute(
                """
                INSERT OR IGNORE INTO paper_trade_snapshots (
                    trade_id,decision_id,strategy,asset,horizon,condition_id,
                    side,status,label,payload_json,observed_at,
                    decision_at,submitted_at,filled_at
                )
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    trade_id,
                    decision_id,
                    strategy,
                    asset,
                    horizon,
                    condition_id,
                    side,
                    status,
                    label,
                    encoded,
                    observed_at.isoformat(),
                    decision_at.isoformat() if decision_at is not None else None,
                    submitted_at.isoformat() if submitted_at is not None else None,
                    filled_at.isoformat() if filled_at is not None else None,
                ),
            )
        stored = self.trade_by_id(trade_id)
        if stored is None:
            raise RuntimeError("paper trade snapshot was not durably recorded")
        return stored

    def save_execution_and_trade_snapshot_once(
        self,
        *,
        idempotency_key: str,
        plan_id: str,
        execution_payload: Mapping[str, object],
        recorded_at: datetime,
        trade_id: str,
        decision_id: str,
        strategy: str,
        asset: str,
        horizon: str,
        condition_id: str,
        side: str,
        status: str,
        trade_payload: Mapping[str, object],
        observed_at: datetime,
        decision_at: datetime | None = None,
        submitted_at: datetime | None = None,
        filled_at: datetime | None = None,
    ) -> tuple[StoredExecution, PaperTradeSnapshot]:
        """Atomically persist paper_executions, audit_events, and paper_trade_snapshots."""

        require_text("idempotency_key", idempotency_key)
        require_text("plan_id", plan_id)
        require_utc("recorded_at", recorded_at)
        require_text("trade_id", trade_id)
        require_text("decision_id", decision_id)
        require_text("strategy", strategy)
        require_text("asset", asset)
        require_text("horizon", horizon)
        require_text("condition_id", condition_id)
        require_text("side", side)
        require_text("status", status)
        require_utc("observed_at", observed_at)
        for ts_name, ts_val in (
            ("decision_at", decision_at),
            ("submitted_at", submitted_at),
            ("filled_at", filled_at),
        ):
            if ts_val is not None:
                require_utc(ts_name, ts_val)

        label = "PAPER / SHADOW — NO REAL ORDER"
        paper_run_id = self.paper_run_id()
        exec_dict = dict(execution_payload)
        trade_dict = dict(trade_payload)
        if paper_run_id is not None:
            exec_dict.setdefault("paper_run_id", paper_run_id)
            trade_dict.setdefault("paper_run_id", paper_run_id)
        if decision_at is not None:
            trade_dict.setdefault("decision_at", decision_at.isoformat())
        if submitted_at is not None:
            trade_dict.setdefault("submitted_at", submitted_at.isoformat())
        if filled_at is not None:
            trade_dict.setdefault("filled_at", filled_at.isoformat())

        encoded_exec = json.dumps(_jsonable(exec_dict), sort_keys=True, separators=(",", ":"))
        incoming_plan_sig = _execution_plan_signature(exec_dict.get("plan"))
        with sqlite3.connect(self._path) as connection:
            connection.execute("BEGIN IMMEDIATE")
            existing_exec_row = connection.execute(
                "SELECT plan_id, payload_json FROM paper_executions WHERE idempotency_key=?",
                (idempotency_key,),
            ).fetchone()
            authoritative_exec_payload: Mapping[str, object] = exec_dict
            if existing_exec_row is not None:
                existing_plan_id = str(existing_exec_row[0])
                if existing_plan_id != plan_id:
                    raise ValueError(
                        f"conflicting retry for idempotency_key={idempotency_key!r}: "
                        f"stored plan_id={existing_plan_id!r} != incoming plan_id={plan_id!r}"
                    )
                existing_payload = json.loads(str(existing_exec_row[1]))
                if isinstance(existing_payload, dict):
                    authoritative_exec_payload = existing_payload
                stored_plan_obj = (
                    existing_payload.get("plan") if isinstance(existing_payload, dict) else None
                )
                stored_plan_sig = _execution_plan_signature(stored_plan_obj)
                if (
                    stored_plan_sig is not None
                    and incoming_plan_sig is not None
                    and stored_plan_sig != incoming_plan_sig
                ):
                    raise ValueError(
                        f"conflicting execution plan retry for idempotency_key={idempotency_key!r}"
                    )
            canonical_economics = _verify_trade_payload_against_execution_payload(
                authoritative_exec_payload,
                strategy=strategy,
                condition_id=condition_id,
                side=side,
                trade_payload=trade_dict,
                idempotency_key=idempotency_key,
                status=status,
            )
            if canonical_economics is not None:
                canonical_shares, canonical_cost = canonical_economics
                if status.upper() == "OPEN" or canonical_cost > Decimal("0"):
                    trade_dict.setdefault("cost_basis_usdc", str(canonical_cost))
                    trade_dict.setdefault("stake", str(canonical_cost))
                    trade_dict.setdefault("shares", str(canonical_shares))
            existing_trade_row = connection.execute(
                "SELECT decision_id, strategy, asset, horizon, condition_id, side, payload_json "
                "FROM paper_trade_snapshots WHERE trade_id=?",
                (trade_id,),
            ).fetchone()
            if existing_trade_row is not None:
                expected_trade_sig = (decision_id, strategy, asset, horizon, condition_id, side)
                actual_trade_sig = tuple(str(col) for col in existing_trade_row[:6])
                if actual_trade_sig != expected_trade_sig:
                    raise ValueError(
                        f"conflicting trade snapshot retry for trade_id={trade_id!r}"
                    )
                stored_trade_payload = json.loads(str(existing_trade_row[6]))
                if isinstance(stored_trade_payload, dict):
                    _verify_matching_trade_payload_economics(
                        stored_trade_payload,
                        trade_dict,
                        trade_id=trade_id,
                    )
            encoded_trade = json.dumps(
                _jsonable(trade_dict), sort_keys=True, separators=(",", ":")
            )
            connection.execute(
                "INSERT OR IGNORE INTO paper_executions VALUES (?,?,?,?)",
                (idempotency_key, plan_id, encoded_exec, recorded_at.isoformat()),
            )
            connection.execute(
                "INSERT OR IGNORE INTO audit_events VALUES (?,?,?,?,?)",
                (
                    f"paper:{idempotency_key}",
                    plan_id,
                    "PAPER_EXECUTION",
                    encoded_exec,
                    recorded_at.isoformat(),
                ),
            )
            connection.execute(
                """
                INSERT OR IGNORE INTO paper_trade_snapshots (
                    trade_id,decision_id,strategy,asset,horizon,condition_id,
                    side,status,label,payload_json,observed_at,
                    decision_at,submitted_at,filled_at
                )
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    trade_id,
                    decision_id,
                    strategy,
                    asset,
                    horizon,
                    condition_id,
                    side,
                    status,
                    label,
                    encoded_trade,
                    observed_at.isoformat(),
                    decision_at.isoformat() if decision_at is not None else None,
                    submitted_at.isoformat() if submitted_at is not None else None,
                    filled_at.isoformat() if filled_at is not None else None,
                ),
            )
        stored_exec = self.get(idempotency_key)
        stored_trade = self.trade_by_id(trade_id)
        if stored_exec is None or stored_trade is None:
            raise RuntimeError("execution and trade snapshot were not atomically recorded")
        return stored_exec, stored_trade

    def save_abstain(
        self,
        *,
        abstain_id: str,
        strategy: str,
        asset: str,
        horizon: str,
        condition_id: str,
        reason: str,
        payload: Mapping[str, object],
        observed_at: datetime,
    ) -> PaperAbstainRecord:
        require_text("abstain_id", abstain_id)
        require_text("strategy", strategy)
        require_text("asset", asset)
        require_text("horizon", horizon)
        require_text("condition_id", condition_id)
        require_text("reason", reason)
        require_utc("observed_at", observed_at)
        encoded_payload = dict(payload)
        if (paper_run_id := self.paper_run_id()) is not None:
            encoded_payload.setdefault("paper_run_id", paper_run_id)
        encoded = json.dumps(_jsonable(encoded_payload), sort_keys=True, separators=(",", ":"))
        with sqlite3.connect(self._path) as connection:
            connection.execute(
                "INSERT OR IGNORE INTO paper_abstains VALUES (?,?,?,?,?,?,?,?)",
                (
                    abstain_id,
                    strategy,
                    asset,
                    horizon,
                    condition_id,
                    reason,
                    encoded,
                    observed_at.isoformat(),
                ),
            )
        stored = self.abstains(
            limit=1,
            reason=reason,
            strategy=strategy,
            asset=asset,
            horizon=horizon,
        )
        if not stored:
            raise RuntimeError("paper abstain record was not durably recorded")
        return stored[0]

    def save_settlement_once(
        self,
        *,
        settlement_id: str,
        trade_id: str,
        condition_id: str,
        official_winning_side: str,
        selected_side: str,
        settlement_source_kind: str,
        settlement_source: str,
        official_resolved_at: datetime | None,
        official_resolution_observed_at: datetime,
        settled_at: datetime,
        filled_shares: Decimal,
        cost_basis_usdc: Decimal,
        payout_usdc: Decimal,
        realized_paper_pnl: Decimal,
        win_loss: str,
        evidence_hash: str,
        payload: Mapping[str, object],
    ) -> PaperTradeSettlement:
        for name, value in (
            ("settlement_id", settlement_id),
            ("trade_id", trade_id),
            ("condition_id", condition_id),
            ("official_winning_side", official_winning_side),
            ("selected_side", selected_side),
            ("settlement_source_kind", settlement_source_kind),
            ("settlement_source", settlement_source),
            ("win_loss", win_loss),
            ("evidence_hash", evidence_hash),
        ):
            require_text(name, value)
        if official_resolved_at is not None:
            require_utc("official_resolved_at", official_resolved_at)
        require_utc("official_resolution_observed_at", official_resolution_observed_at)
        require_utc("settled_at", settled_at)
        require_decimal("filled_shares", filled_shares, minimum=Decimal("0"))
        require_decimal("cost_basis_usdc", cost_basis_usdc, minimum=Decimal("0"))
        require_decimal("payout_usdc", payout_usdc, minimum=Decimal("0"))
        require_decimal("realized_paper_pnl", realized_paper_pnl)
        encoded_payload = dict(payload)
        if (paper_run_id := self.paper_run_id()) is not None:
            encoded_payload.setdefault("paper_run_id", paper_run_id)
        encoded = json.dumps(_jsonable(encoded_payload), sort_keys=True, separators=(",", ":"))
        values = (
            settlement_id,
            trade_id,
            condition_id,
            official_winning_side,
            selected_side,
            settlement_source_kind,
            settlement_source,
            official_resolved_at.isoformat() if official_resolved_at is not None else None,
            official_resolution_observed_at.isoformat(),
            settled_at.isoformat(),
            str(filled_shares),
            str(cost_basis_usdc),
            str(payout_usdc),
            str(realized_paper_pnl),
            win_loss,
            evidence_hash,
            encoded,
        )
        with sqlite3.connect(self._path) as connection:
            existing = connection.execute(
                "SELECT settlement_id,trade_id,condition_id,official_winning_side,"
                "selected_side,settlement_source_kind,settlement_source,official_resolved_at,"
                "official_resolution_observed_at,settled_at,filled_shares,cost_basis_usdc,"
                "payout_usdc,realized_paper_pnl,win_loss,evidence_hash,payload_json "
                "FROM paper_trade_settlements "
                "WHERE trade_id=?",
                (trade_id,),
            ).fetchone()
            if existing is not None:
                stored = _settlement_from_row(existing)
                if (
                    stored.official_winning_side != official_winning_side
                    or stored.selected_side != selected_side
                    or stored.win_loss != win_loss
                    or stored.payout_usdc != payout_usdc
                    or stored.realized_paper_pnl != realized_paper_pnl
                ):
                    raise RuntimeError("conflicting PAPER settlement for trade")
                return stored
            connection.execute(
                """
                INSERT INTO paper_trade_settlements
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                values,
            )
            connection.execute(
                "INSERT OR IGNORE INTO audit_events VALUES (?,?,?,?,?)",
                (
                    f"paper-settlement:{trade_id}",
                    trade_id,
                    "PAPER_SETTLEMENT",
                    encoded,
                    settled_at.isoformat(),
                ),
            )
        inserted = self.settlement_for_trade(trade_id)
        if inserted is None:
            raise RuntimeError("paper settlement was not durably recorded")
        return inserted

    def settlement_for_trade(self, trade_id: str) -> PaperTradeSettlement | None:
        require_text("trade_id", trade_id)
        with sqlite3.connect(self._path) as connection:
            row = connection.execute(
                "SELECT settlement_id,trade_id,condition_id,official_winning_side,"
                "selected_side,settlement_source_kind,settlement_source,official_resolved_at,"
                "official_resolution_observed_at,settled_at,filled_shares,cost_basis_usdc,"
                "payout_usdc,realized_paper_pnl,win_loss,evidence_hash,payload_json "
                "FROM paper_trade_settlements "
                "WHERE trade_id=?",
                (trade_id,),
            ).fetchone()
        return None if row is None else _settlement_from_row(row)

    def settlements(self) -> tuple[PaperTradeSettlement, ...]:
        with sqlite3.connect(self._path) as connection:
            rows = connection.execute(
                "SELECT settlement_id,trade_id,condition_id,official_winning_side,"
                "selected_side,settlement_source_kind,settlement_source,official_resolved_at,"
                "official_resolution_observed_at,settled_at,filled_shares,cost_basis_usdc,"
                "payout_usdc,realized_paper_pnl,win_loss,evidence_hash,payload_json "
                "FROM paper_trade_settlements "
                "ORDER BY settled_at DESC"
            ).fetchall()
        return tuple(_settlement_from_row(row) for row in rows)

    def save_corpus_label_task(
        self,
        *,
        condition_id: str,
        evidence_hash: str,
        state: str,
        attempted_at: datetime,
        next_attempt_at: datetime | None,
        reason: str,
        payload: Mapping[str, object],
    ) -> PaperCorpusLabelTask:
        require_text("condition_id", condition_id)
        require_text("evidence_hash", evidence_hash)
        require_text("state", state)
        require_text("reason", reason)
        require_utc("attempted_at", attempted_at)
        if next_attempt_at is not None:
            require_utc("next_attempt_at", next_attempt_at)
        encoded = json.dumps(
            _jsonable(dict(payload) | {"reason": reason}),
            sort_keys=True,
            separators=(",", ":"),
        )
        with sqlite3.connect(self._path) as connection:
            connection.execute(
                """
                INSERT INTO paper_corpus_label_tasks
                    (condition_id,evidence_hash,state,last_attempt_at,next_attempt_at,
                     attempt_count,last_reason,payload_json)
                VALUES (?,?,?,?,?,?,?,?)
                ON CONFLICT(condition_id,evidence_hash) DO UPDATE SET
                    state=excluded.state,
                    last_attempt_at=excluded.last_attempt_at,
                    next_attempt_at=excluded.next_attempt_at,
                    attempt_count=paper_corpus_label_tasks.attempt_count + 1,
                    last_reason=excluded.last_reason,
                    payload_json=excluded.payload_json
                """,
                (
                    condition_id,
                    evidence_hash,
                    state,
                    attempted_at.isoformat(),
                    next_attempt_at.isoformat() if next_attempt_at is not None else None,
                    1,
                    reason,
                    encoded,
                ),
            )
        stored = self.corpus_label_task(condition_id, evidence_hash)
        if stored is None:
            raise RuntimeError("paper corpus label task was not durably recorded")
        return stored

    def corpus_label_task(
        self, condition_id: str, evidence_hash: str
    ) -> PaperCorpusLabelTask | None:
        require_text("condition_id", condition_id)
        require_text("evidence_hash", evidence_hash)
        with sqlite3.connect(self._path) as connection:
            row = connection.execute(
                "SELECT condition_id,evidence_hash,state,last_attempt_at,next_attempt_at,"
                "attempt_count,last_reason,payload_json FROM paper_corpus_label_tasks "
                "WHERE condition_id=? AND evidence_hash=?",
                (condition_id, evidence_hash),
            ).fetchone()
        return None if row is None else _corpus_label_task_from_row(row)

    def corpus_label_task_summary(self, *, limit: int = 25) -> dict[str, object]:
        """Return bounded read-only corpus labeler throughput/backlog evidence."""

        bounded_limit = min(max(limit, 1), 100)
        if not self._path.exists():
            return {
                "status": "PAPER_LABEL_TASKS_NOT_INITIALIZED",
                "total_tasks": 0,
                "state_counts": {},
                "reason_counts": {},
                "recent_tasks": [],
            }
        with sqlite3.connect(self._path) as connection:
            try:
                totals = connection.execute(
                    "SELECT COUNT(*),SUM(attempt_count) FROM paper_corpus_label_tasks"
                ).fetchone()
                timing = connection.execute(
                    """
                    SELECT MIN(last_attempt_at),MAX(last_attempt_at),
                           SUM(CASE WHEN state='LABELED' THEN 1 ELSE 0 END)
                    FROM paper_corpus_label_tasks
                    """
                ).fetchone()
                state_rows = connection.execute(
                    """
                    SELECT state,COUNT(*)
                    FROM paper_corpus_label_tasks
                    GROUP BY state
                    ORDER BY state
                    """
                ).fetchall()
                reason_rows = connection.execute(
                    """
                    SELECT last_reason,COUNT(*)
                    FROM paper_corpus_label_tasks
                    GROUP BY last_reason
                    ORDER BY last_reason
                    """
                ).fetchall()
                recent_rows = connection.execute(
                    """
                    SELECT condition_id,evidence_hash,state,last_attempt_at,next_attempt_at,
                           attempt_count,last_reason,payload_json
                    FROM paper_corpus_label_tasks
                    ORDER BY last_attempt_at DESC
                    LIMIT ?
                    """,
                    (bounded_limit,),
                ).fetchall()
            except sqlite3.OperationalError as exc:
                return {
                    "status": "PAPER_LABEL_TASKS_SCHEMA_UNAVAILABLE",
                    "reason": type(exc).__name__,
                    "total_tasks": 0,
                    "state_counts": {},
                    "reason_counts": {},
                    "recent_tasks": [],
                }
        recent_tasks = []
        for row in recent_rows:
            payload = json.loads(str(row[7]))
            if not isinstance(payload, dict):
                payload = {}
            recent_tasks.append(
                {
                    "condition_id": str(row[0]),
                    "evidence_hash": str(row[1]),
                    "state": str(row[2]),
                    "last_attempt_at": None if row[3] is None else str(row[3]),
                    "next_attempt_at": None if row[4] is None else str(row[4]),
                    "attempt_count": int(row[5] or 0),
                    "last_reason": None if row[6] is None else str(row[6]),
                    "market_id": payload.get("market_id"),
                    "asset": payload.get("asset"),
                    "horizon": payload.get("horizon"),
                    "resolver_status": payload.get("status"),
                    "resolver_reason": payload.get("reason"),
                    "rows_attached": payload.get("rows_attached"),
                }
            )
        return {
            "status": "PAPER_CORPUS_LABEL_TASKS_READY",
            "total_tasks": int((totals or (0, 0))[0] or 0),
            "total_attempts": int((totals or (0, 0))[1] or 0),
            "first_attempt_at": None if timing is None or timing[0] is None else str(timing[0]),
            "last_attempt_at": None if timing is None or timing[1] is None else str(timing[1]),
            "labeled_task_count": int((timing or (None, None, 0))[2] or 0),
            "labels_per_minute_observed_window": _labels_per_minute_observed_window(timing),
            "state_counts": {str(row[0]): int(row[1] or 0) for row in state_rows},
            "reason_counts": {
                str(row[0] or "UNKNOWN"): int(row[1] or 0) for row in reason_rows
            },
            "recent_tasks": recent_tasks,
            "batch_policy": {
                "default_max_conditions_per_pass": 1,
                "hard_max_conditions_per_pass": 10,
                "changed_in_p2_2b": False,
            },
        }

    def latest_corpus_label_tasks_by_condition(self) -> dict[str, PaperCorpusLabelTask]:
        """Return the newest label task per condition for read-only backlog diagnostics."""

        if not self._path.exists():
            return {}
        with sqlite3.connect(self._path) as connection:
            try:
                rows = connection.execute(
                    """
                    SELECT condition_id,evidence_hash,state,last_attempt_at,next_attempt_at,
                           attempt_count,last_reason,payload_json
                    FROM paper_corpus_label_tasks
                    ORDER BY condition_id ASC, last_attempt_at DESC
                    """
                ).fetchall()
            except sqlite3.OperationalError:
                return {}
        latest: dict[str, PaperCorpusLabelTask] = {}
        for row in rows:
            condition_id = str(row[0])
            if condition_id not in latest:
                latest[condition_id] = _corpus_label_task_from_row(row)
        return latest

    def corpus_label_attempt_totals_by_condition(self) -> dict[str, int]:
        """Return total label attempts per condition across all evidence_hash rows (F15)."""

        if not self._path.exists():
            return {}
        with sqlite3.connect(self._path) as connection:
            try:
                rows = connection.execute(
                    """
                    SELECT condition_id, COALESCE(SUM(attempt_count), 0)
                    FROM paper_corpus_label_tasks
                    GROUP BY condition_id
                    """
                ).fetchall()
            except sqlite3.OperationalError:
                return {}
        return {str(row[0]): int(row[1] or 0) for row in rows}

    def save_identity_overlay_once(
        self,
        *,
        condition_id: str,
        status: str,
        asset: str,
        horizon: str,
        source_kind: str,
        source: str,
        retrieved_at: datetime,
        verified_at: datetime,
        evidence_hash: str,
        market_id: str | None = None,
        window_start: datetime | None = None,
        window_end: datetime | None = None,
        outcome_tokens: Mapping[str, object] | None = None,
        blocker_reason: str | None = None,
        payload: Mapping[str, object] | None = None,
    ) -> PaperTradeIdentityOverlay:
        require_text("condition_id", condition_id)
        require_text("status", status)
        require_text("asset", asset)
        require_text("horizon", horizon)
        require_text("source_kind", source_kind)
        require_text("source", source)
        require_text("evidence_hash", evidence_hash)
        require_utc("retrieved_at", retrieved_at)
        require_utc("verified_at", verified_at)
        if market_id is not None:
            require_text("market_id", market_id)
        if window_start is not None:
            require_utc("window_start", window_start)
        if window_end is not None:
            require_utc("window_end", window_end)
        token_payload = dict(outcome_tokens or {})
        overlay_payload = dict(payload or {})
        values = (
            condition_id,
            status,
            market_id,
            asset,
            horizon,
            window_start.isoformat() if window_start is not None else None,
            window_end.isoformat() if window_end is not None else None,
            json.dumps(_jsonable(token_payload), sort_keys=True, separators=(",", ":")),
            source_kind,
            source,
            retrieved_at.isoformat(),
            verified_at.isoformat(),
            evidence_hash,
            blocker_reason,
            json.dumps(_jsonable(overlay_payload), sort_keys=True, separators=(",", ":")),
        )
        with sqlite3.connect(self._path) as connection:
            existing = connection.execute(
                "SELECT condition_id,status,market_id,asset,horizon,window_start,window_end,"
                "outcome_tokens_json,source_kind,source,retrieved_at,verified_at,evidence_hash,"
                "blocker_reason,payload_json FROM paper_trade_identity_overlays "
                "WHERE condition_id=?",
                (condition_id,),
            ).fetchone()
            if existing is not None:
                stored = _identity_overlay_from_row(existing)
                if (
                    stored.status != status
                    or stored.market_id != market_id
                    or stored.asset != asset
                    or stored.horizon != horizon
                    or stored.window_start != window_start
                    or stored.window_end != window_end
                    or dict(stored.outcome_tokens) != token_payload
                    or stored.evidence_hash != evidence_hash
                    or stored.blocker_reason != blocker_reason
                ):
                    raise RuntimeError("conflicting paper identity overlay")
                return stored
            connection.execute(
                "INSERT INTO paper_trade_identity_overlays VALUES "
                "(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                values,
            )
        inserted = self.identity_overlay(condition_id)
        if inserted is None:
            raise RuntimeError("paper identity overlay was not durably recorded")
        return inserted

    def identity_overlay(self, condition_id: str) -> PaperTradeIdentityOverlay | None:
        require_text("condition_id", condition_id)
        with sqlite3.connect(self._path) as connection:
            row = connection.execute(
                "SELECT condition_id,status,market_id,asset,horizon,window_start,window_end,"
                "outcome_tokens_json,source_kind,source,retrieved_at,verified_at,evidence_hash,"
                "blocker_reason,payload_json FROM paper_trade_identity_overlays "
                "WHERE condition_id=?",
                (condition_id,),
            ).fetchone()
        return None if row is None else _identity_overlay_from_row(row)

    def identity_overlay_counts(self) -> dict[str, int]:
        with sqlite3.connect(self._path) as connection:
            rows = connection.execute(
                "SELECT status,COUNT(*) FROM paper_trade_identity_overlays GROUP BY status"
            ).fetchall()
        counts = {str(status): int(count) for status, count in rows}
        return {
            "identity_recovered_count": counts.get("RECOVERED", 0),
            "identity_blocked_count": counts.get("BLOCKED", 0),
        }

    def settlement_attempt(self, condition_id: str) -> PaperSettlementConditionAttempt | None:
        require_text("condition_id", condition_id)
        with sqlite3.connect(self._path) as connection:
            row = connection.execute(
                "SELECT condition_id,state,last_attempt_at,next_attempt_at,attempt_count,"
                "last_reason,last_error,last_successful_settlement_at,payload_json "
                "FROM paper_settlement_condition_attempts WHERE condition_id=?",
                (condition_id,),
            ).fetchone()
        return None if row is None else _settlement_attempt_from_row(row)

    def save_settlement_condition_attempt(
        self,
        *,
        condition_id: str,
        state: str,
        attempted_at: datetime,
        next_attempt_at: datetime | None,
        reason: str,
        error: str | None = None,
        successful_at: datetime | None = None,
        payload: Mapping[str, object] | None = None,
    ) -> PaperSettlementConditionAttempt:
        require_text("condition_id", condition_id)
        require_text("state", state)
        require_text("reason", reason)
        require_utc("attempted_at", attempted_at)
        if next_attempt_at is not None:
            require_utc("next_attempt_at", next_attempt_at)
        if successful_at is not None:
            require_utc("successful_at", successful_at)
        encoded = json.dumps(_jsonable(dict(payload or {})), sort_keys=True, separators=(",", ":"))
        with sqlite3.connect(self._path) as connection:
            connection.execute(
                """
                INSERT INTO paper_settlement_condition_attempts
                    (condition_id,state,last_attempt_at,next_attempt_at,attempt_count,
                     last_reason,last_error,last_successful_settlement_at,payload_json)
                VALUES (?,?,?,?,?,?,?,?,?)
                ON CONFLICT(condition_id) DO UPDATE SET
                    state=excluded.state,
                    last_attempt_at=excluded.last_attempt_at,
                    next_attempt_at=excluded.next_attempt_at,
                    attempt_count=paper_settlement_condition_attempts.attempt_count + 1,
                    last_reason=excluded.last_reason,
                    last_error=excluded.last_error,
                    last_successful_settlement_at=COALESCE(
                        excluded.last_successful_settlement_at,
                        paper_settlement_condition_attempts.last_successful_settlement_at
                    ),
                    payload_json=excluded.payload_json
                """,
                (
                    condition_id,
                    state,
                    attempted_at.isoformat(),
                    next_attempt_at.isoformat() if next_attempt_at is not None else None,
                    1,
                    reason,
                    error,
                    successful_at.isoformat() if successful_at is not None else None,
                    encoded,
                ),
            )
        stored = self.settlement_attempt(condition_id)
        if stored is None:
            raise RuntimeError("paper settlement condition attempt was not durably recorded")
        return stored

    def due_settlement_conditions(
        self, condition_ids: tuple[str, ...], *, now: datetime
    ) -> tuple[str, ...]:
        require_utc("now", now)
        if not condition_ids:
            return ()
        unique: list[str] = []
        seen: set[str] = set()
        for condition_id in condition_ids:
            require_text("condition_id", condition_id)
            if condition_id not in seen:
                seen.add(condition_id)
                unique.append(condition_id)
        with sqlite3.connect(self._path) as connection:
            rows = connection.execute(
                "SELECT condition_id,state,next_attempt_at,payload_json "
                "FROM paper_settlement_condition_attempts "
                f"WHERE condition_id IN ({','.join('?' for _ in unique)})",
                tuple(unique),
            ).fetchall()
        attempts = {str(row[0]): (str(row[1]), row[2], str(row[3])) for row in rows}
        due: list[str] = []
        for condition_id in unique:
            attempt = attempts.get(condition_id)
            if attempt is None:
                due.append(condition_id)
                continue
            state, raw_next, raw_payload = attempt
            if state in {"SETTLED", "BLOCKED_PERMANENT"}:
                continue
            if state == "BLOCKED_RETRYABLE" and _settlement_resolver_version(raw_payload) != (
                "POLYMARKET_SETTLEMENT_V2"
            ):
                due.append(condition_id)
                continue
            if raw_next is None:
                due.append(condition_id)
                continue
            if datetime.fromisoformat(str(raw_next)) <= now:
                due.append(condition_id)
        return tuple(due)

    def settlement_queue_summary(
        self, *, condition_ids: tuple[str, ...] = (), now: datetime | None = None
    ) -> dict[str, object]:
        if now is None:
            now = datetime.now(UTC)
        require_utc("now", now)
        clauses: list[str] = []
        params: list[object] = []
        if condition_ids:
            unique = tuple(dict.fromkeys(condition_ids))
            clauses.append(f"condition_id IN ({','.join('?' for _ in unique)})")
            params.extend(unique)
        query = (
            "SELECT condition_id,state,last_attempt_at,next_attempt_at,attempt_count,"
            "last_reason,last_error,last_successful_settlement_at,payload_json "
            "FROM paper_settlement_condition_attempts"
        )
        if clauses:
            query += " WHERE " + " AND ".join(clauses)
        with sqlite3.connect(self._path) as connection:
            rows = connection.execute(query, tuple(params)).fetchall()
        attempts = tuple(_settlement_attempt_from_row(row) for row in rows)
        due = tuple(
            item
            for item in attempts
            if item.state not in {"SETTLED", "BLOCKED_PERMANENT"}
            and (item.next_attempt_at is None or item.next_attempt_at <= now)
        )
        pending = tuple(item for item in attempts if item.state == "PENDING")
        blocked = tuple(
            item
            for item in attempts
            if item.state in {"BLOCKED_RETRYABLE", "BLOCKED_PERMANENT"}
        )
        last_attempted = max(
            (item for item in attempts if item.last_attempt_at is not None),
            key=lambda item: item.last_attempt_at or datetime.min.replace(tzinfo=UTC),
            default=None,
        )
        successful = max(
            (item for item in attempts if item.last_successful_settlement_at is not None),
            key=lambda item: item.last_successful_settlement_at
            or datetime.min.replace(tzinfo=UTC),
            default=None,
        )
        return {
            "settlement_queue_due_condition_count": len(due),
            "settlement_pending_condition_count": len(pending),
            "settlement_blocked_condition_count": len(blocked),
            "last_attempted_condition": last_attempted.condition_id
            if last_attempted is not None
            else None,
            "last_attempt_reason": last_attempted.last_reason
            if last_attempted is not None
            else None,
            "last_successful_settlement_at": (
                successful.last_successful_settlement_at.isoformat()
                if successful is not None and successful.last_successful_settlement_at is not None
                else None
            ),
        }

    def trades(
        self,
        *,
        asset: str | None = None,
        horizon: str | None = None,
        strategy: str | None = None,
        side: str | None = None,
        status: str | None = None,
        win_loss: str | None = None,
        start: datetime | None = None,
        end: datetime | None = None,
        limit: int = 250,
        offset: int = 0,
    ) -> tuple[PaperTradeSnapshot, ...]:
        if limit < 1:
            raise ValueError("limit must be positive")
        if offset < 0:
            raise ValueError("offset must be non-negative")
        clauses: list[str] = []
        params: list[object] = []
        post_status = status
        post_win_loss = win_loss
        for column, value in (
            ("asset", asset),
            ("horizon", horizon),
            ("strategy", strategy),
            ("side", side),
        ):
            if value is not None:
                require_text(column, value)
                clauses.append(f"{column}=?")
                params.append(value)
        if post_status is not None:
            require_text("status", post_status)
        if post_win_loss is not None:
            require_text("win_loss", post_win_loss)
        if start is not None:
            require_utc("start", start)
            clauses.append("observed_at>=?")
            params.append(start.isoformat())
        if end is not None:
            require_utc("end", end)
            clauses.append("observed_at<=?")
            params.append(end.isoformat())
        query = (
            "SELECT trade_id,decision_id,strategy,asset,horizon,condition_id,side,status,"
            "label,payload_json,observed_at FROM paper_trade_snapshots"
        )
        if clauses:
            query += " WHERE " + " AND ".join(clauses)
        query += " ORDER BY observed_at DESC"
        sql_limited = post_status is None and post_win_loss is None
        if sql_limited:
            query += " LIMIT ? OFFSET ?"
            params.extend([limit, offset])
        with sqlite3.connect(self._path) as connection:
            rows = connection.execute(query, tuple(params)).fetchall()
        trades = tuple(self._overlay_trade(_trade_from_row(row)) for row in rows)
        if post_status is not None:
            trades = tuple(item for item in trades if item.status == post_status)
        if post_win_loss is not None:
            trades = tuple(item for item in trades if item.payload.get("win_loss") == post_win_loss)
        if sql_limited:
            return trades
        return trades[offset : offset + limit]

    def unsettled_trade_snapshots(
        self,
        *,
        strategy: str,
        status: str,
        limit: int = 250,
    ) -> tuple[PaperTradeSnapshot, ...]:
        """Return immutable trade snapshots without settlement overlays.

        Settlement scanning needs the append-only execution records that do not already
        have a settlement row.  The public ``trades()`` reader intentionally overlays
        settlement state for dashboards; using it here would repeatedly re-read settled
        legacy OPEN snapshots and perform one settlement lookup per row.
        """

        require_text("strategy", strategy)
        require_text("status", status)
        if limit < 1:
            raise ValueError("limit must be positive")
        with sqlite3.connect(self._path) as connection:
            rows = connection.execute(
                """
                SELECT s.trade_id,s.decision_id,s.strategy,s.asset,s.horizon,
                       s.condition_id,s.side,s.status,s.label,s.payload_json,s.observed_at
                FROM paper_trade_snapshots AS s
                LEFT JOIN paper_trade_settlements AS settled
                    ON settled.trade_id = s.trade_id
                WHERE s.strategy=? AND s.status=? AND settled.trade_id IS NULL
                ORDER BY s.observed_at DESC
                LIMIT ?
                """,
                (strategy, status, limit),
            ).fetchall()
        return tuple(_trade_from_row(row) for row in rows)

    def trade_by_id(self, trade_id: str) -> PaperTradeSnapshot | None:
        require_text("trade_id", trade_id)
        with sqlite3.connect(self._path) as connection:
            row = connection.execute(
                "SELECT trade_id,decision_id,strategy,asset,horizon,condition_id,side,status,"
                "label,payload_json,observed_at FROM paper_trade_snapshots WHERE trade_id=?",
                (trade_id,),
            ).fetchone()
        return None if row is None else self._overlay_trade(_trade_from_row(row))

    def abstains(
        self,
        *,
        reason: str | None = None,
        strategy: str | None = None,
        asset: str | None = None,
        horizon: str | None = None,
        limit: int = 250,
        offset: int = 0,
    ) -> tuple[PaperAbstainRecord, ...]:
        if limit < 1:
            raise ValueError("limit must be positive")
        if offset < 0:
            raise ValueError("offset must be non-negative")
        clauses: list[str] = []
        params: list[object] = []
        for column, value in (
            ("reason", reason),
            ("strategy", strategy),
            ("asset", asset),
            ("horizon", horizon),
        ):
            if value is not None:
                require_text(column, value)
                clauses.append(f"{column}=?")
                params.append(value)
        query = (
            "SELECT abstain_id,strategy,asset,horizon,condition_id,reason,payload_json,"
            "observed_at FROM paper_abstains"
        )
        if clauses:
            query += " WHERE " + " AND ".join(clauses)
        query += " ORDER BY observed_at DESC LIMIT ? OFFSET ?"
        params.extend((limit, offset))
        with sqlite3.connect(self._path) as connection:
            rows = connection.execute(query, tuple(params)).fetchall()
        return tuple(_abstain_from_row(row) for row in rows)

    def summary(
        self,
        *,
        initial_equity: Decimal | None = None,
        now: datetime | None = None,
    ) -> dict[str, object]:
        if initial_equity is None:
            initial_equity = self.paper_initial_equity()
        require_decimal("initial_equity", initial_equity, minimum=Decimal("0"))
        if now is None:
            now = datetime.now(UTC)
        require_utc("now", now)
        trades = self.trades(limit=100_000)
        realized_pnl = sum(
            (Decimal(str(item.payload.get("realized_paper_pnl", "0"))) for item in trades),
            Decimal("0"),
        )
        total_fees = sum(
            (Decimal(str(item.payload.get("fee", "0"))) for item in trades),
            Decimal("0"),
        )
        settled = tuple(item for item in trades if item.status == "SETTLED")
        open_trades = tuple(item for item in trades if item.status == "OPEN")
        acknowledged = tuple(item for item in trades if item.status == "ACKNOWLEDGED")
        pending = tuple(item for item in trades if item.status == "SETTLEMENT_PENDING")
        wins = sum(1 for item in settled if item.payload.get("win_loss") == "WIN")
        losses = sum(1 for item in settled if item.payload.get("win_loss") == "LOSS")
        voids = sum(1 for item in settled if item.payload.get("win_loss") == "VOID")
        settled_cost_basis = sum(
            (_capital_basis(item) for item in settled),
            Decimal("0"),
        )
        net_edges = [
            Decimal(str(item.payload["net_edge"]))
            for item in trades
            if item.payload.get("net_edge") is not None
        ]
        overlays = {
            item.condition_id: self.identity_overlay(item.condition_id) for item in open_trades
        }
        open_cost_basis = sum(
            (_capital_basis(item) for item in open_trades),
            Decimal("0"),
        )
        directional_open_trades = tuple(
            item for item in open_trades if item.strategy == "DIRECTIONAL_EDGE"
        )
        structural_open_trades = tuple(
            item for item in open_trades if item.strategy == "STRUCTURAL_ARBITRAGE"
        )
        directional_settled = tuple(
            item for item in settled if item.strategy == "DIRECTIONAL_EDGE"
        )
        structural_settled = tuple(
            item for item in settled if item.strategy == "STRUCTURAL_ARBITRAGE"
        )
        directional_acknowledged = tuple(
            item for item in acknowledged if item.strategy == "DIRECTIONAL_EDGE"
        )
        structural_acknowledged = tuple(
            item for item in acknowledged if item.strategy == "STRUCTURAL_ARBITRAGE"
        )
        directional_realized_pnl = sum(
            (
                Decimal(str(item.payload.get("realized_paper_pnl", "0")))
                for item in directional_settled
            ),
            Decimal("0"),
        )
        structural_realized_pnl = sum(
            (
                Decimal(str(item.payload.get("realized_paper_pnl", "0")))
                for item in structural_settled
            ),
            Decimal("0"),
        )
        # F07: Compute daily PnL strictly by explicit UTC settlement day boundary [00:00Z, +24h),
        # cleanly separated from cumulative all-time PnL and cumulative drawdown.
        utc_day_start = datetime(now.year, now.month, now.day, tzinfo=UTC)
        utc_day_end = utc_day_start + timedelta(days=1)
        settlement_times = _settlement_timestamps_by_trade_id(self._path)

        def _is_settled_today(item: PaperTradeSnapshot) -> bool:
            settled_ts = (
                settlement_times.get(item.trade_id)
                or _payload_datetime(item.payload.get("settled_at"))
                or _payload_datetime(item.payload.get("official_resolved_at"))
                or item.observed_at
            )
            return utc_day_start <= settled_ts < utc_day_end

        realized_pnl_today = sum(
            (
                Decimal(str(item.payload.get("realized_paper_pnl", "0")))
                for item in settled
                if _is_settled_today(item)
            ),
            Decimal("0"),
        )
        directional_realized_pnl_today = sum(
            (
                Decimal(str(item.payload.get("realized_paper_pnl", "0")))
                for item in directional_settled
                if _is_settled_today(item)
            ),
            Decimal("0"),
        )
        structural_realized_pnl_today = sum(
            (
                Decimal(str(item.payload.get("realized_paper_pnl", "0")))
                for item in structural_settled
                if _is_settled_today(item)
            ),
            Decimal("0"),
        )
        directional_open_cost_basis = sum(
            (_capital_basis(item) for item in directional_open_trades),
            Decimal("0"),
        )
        structural_open_cost_basis = sum(
            (_capital_basis(item) for item in structural_open_trades),
            Decimal("0"),
        )
        unfilled_reservations = sum(
            (_capital_basis(item) for item in acknowledged),
            Decimal("0"),
        )
        directional_unfilled_reservations = sum(
            (_capital_basis(item) for item in directional_acknowledged),
            Decimal("0"),
        )
        structural_unfilled_reservations = sum(
            (_capital_basis(item) for item in structural_acknowledged),
            Decimal("0"),
        )
        known_active_open_cost_basis = sum(
            (
                _capital_basis(item)
                for item in open_trades
                if (window_end := _effective_window_end(item, overlays.get(item.condition_id)))
                is not None
                and window_end > now
            ),
            Decimal("0"),
        )
        known_expired_unsettled_cost_basis = sum(
            (
                _capital_basis(item)
                for item in open_trades
                if (window_end := _effective_window_end(item, overlays.get(item.condition_id)))
                is not None
                and window_end <= now
            ),
            Decimal("0"),
        )
        unknown_window_open_cost_basis = sum(
            (
                _capital_basis(item)
                for item in open_trades
                if _effective_window_end(item, overlays.get(item.condition_id)) is None
            ),
            Decimal("0"),
        )
        structural_unknown_window_open_cost_basis = sum(
            (
                _capital_basis(item)
                for item in structural_open_trades
                if _effective_window_end(item, overlays.get(item.condition_id)) is None
            ),
            Decimal("0"),
        )
        legacy_missing_window_end_count = sum(
            1 for item in open_trades if _payload_datetime(item.payload.get("window_end")) is None
        )
        effective_identity_missing_trade_count = sum(
            1
            for item in open_trades
            if _effective_window_end(item, overlays.get(item.condition_id)) is None
        )
        open_unique_condition_count = len({item.condition_id for item in open_trades})
        identity_counts = self.identity_overlay_counts()
        settlement_queue = self.settlement_queue_summary(
            condition_ids=tuple(item.condition_id for item in open_trades),
            now=now,
        )
        raw_available_capital = (
            initial_equity + realized_pnl - open_cost_basis - unfilled_reservations
        )
        spendable_capital = max(Decimal("0"), raw_available_capital)
        directional_raw_available_capital = (
            initial_equity
            + directional_realized_pnl
            - directional_open_cost_basis
            - directional_unfilled_reservations
        )
        directional_spendable_capital = max(
            Decimal("0"), directional_raw_available_capital
        )
        structural_raw_available_capital = (
            initial_equity
            + structural_realized_pnl
            - structural_open_cost_basis
            - structural_unfilled_reservations
        )
        structural_spendable_capital = max(
            Decimal("0"), structural_raw_available_capital
        )
        run_metadata = self.run_metadata()
        return {
            "label": "PAPER / SHADOW — NO REAL ORDER",
            "paper_run_id": run_metadata.paper_run_id if run_metadata is not None else None,
            "paper_run_started_at": (
                run_metadata.started_at.isoformat() if run_metadata is not None else None
            ),
            "paper_run_archive_path": (
                run_metadata.archive_path if run_metadata is not None else None
            ),
            "paper_run_label": "40 USDC CLEAN BURN-IN"
            if initial_equity == Decimal("40.00")
            else "PAPER RUN",
            "initial_equity": str(initial_equity),
            "paper_initial_equity": str(initial_equity),
            "paper_current_equity": str(initial_equity + realized_pnl),
            "available_capital": str(raw_available_capital),
            "raw_available_capital": str(raw_available_capital),
            "spendable_capital": str(spendable_capital),
            "realized_pnl": str(realized_pnl),
            "daily_pnl_utc_day": utc_day_start.date().isoformat(),
            "realized_pnl_today": str(realized_pnl_today),
            "directional_realized_pnl_today": str(directional_realized_pnl_today),
            "structural_realized_pnl_today": str(structural_realized_pnl_today),
            "open_cost_basis": str(open_cost_basis),
            "directional_realized_pnl": str(directional_realized_pnl),
            "directional_open_cost_basis": str(directional_open_cost_basis),
            "directional_open_trade_count": len(directional_open_trades),
            "directional_unfilled_reservations": str(
                directional_unfilled_reservations
            ),
            "directional_raw_available_capital": str(
                directional_raw_available_capital
            ),
            "directional_spendable_capital": str(directional_spendable_capital),
            "directional_current_equity": str(initial_equity + directional_realized_pnl),
            "structural_realized_pnl": str(structural_realized_pnl),
            "structural_open_cost_basis": str(structural_open_cost_basis),
            "structural_open_trade_count": len(structural_open_trades),
            "structural_unfilled_reservations": str(
                structural_unfilled_reservations
            ),
            "structural_raw_available_capital": str(structural_raw_available_capital),
            "structural_spendable_capital": str(structural_spendable_capital),
            "structural_current_equity": str(initial_equity + structural_realized_pnl),
            "structural_unknown_window_open_cost_basis": str(
                structural_unknown_window_open_cost_basis
            ),
            "known_active_open_cost_basis": str(known_active_open_cost_basis),
            "known_expired_unsettled_cost_basis": str(known_expired_unsettled_cost_basis),
            "unknown_window_open_cost_basis": str(unknown_window_open_cost_basis),
            "expired_but_unsettled_cost_basis": str(known_expired_unsettled_cost_basis),
            "unfilled_reservations": str(unfilled_reservations),
            "unrealized_open_exposure": str(open_cost_basis),
            "open_positions": len(open_trades),
            "open_trade_count": len(open_trades),
            "open_unique_condition_count": open_unique_condition_count,
            "legacy_missing_window_end_count": legacy_missing_window_end_count,
            "raw_snapshot_missing_window_end_count": legacy_missing_window_end_count,
            "effective_identity_missing_trade_count": effective_identity_missing_trade_count,
            **identity_counts,
            "identity_recovered_condition_count": identity_counts["identity_recovered_count"],
            **settlement_queue,
            "settlement_pending": len(pending),
            "settled_trades": len(settled),
            "wins": wins,
            "losses": losses,
            "voids": voids,
            "win_rate": str(Decimal(wins) / Decimal(len(settled))) if settled else "0",
            "roi": str(realized_pnl / settled_cost_basis) if settled_cost_basis else "0",
            "total_fees": str(total_fees),
            "average_net_edge": str(sum(net_edges, Decimal("0")) / Decimal(len(net_edges)))
            if net_edges
            else "0",
            "maximum_drawdown": str(_maximum_drawdown(trades)),
            "current_losing_streak": _current_losing_streak(trades),
        }

    def performance(self, *, strategy: str = "DIRECTIONAL_EDGE") -> dict[str, object]:
        require_text("strategy", strategy)
        trades = self.trades(strategy=strategy, limit=100_000)
        summary = self.summary()
        buckets: dict[str, dict[str, object]] = {}
        for item in trades:
            key = f"{item.asset}-{item.horizon}"
            bucket = buckets.setdefault(
                key,
                {
                    "asset": item.asset,
                    "horizon": item.horizon,
                    "total_trades": 0,
                    "open_positions": 0,
                    "settled_trades": 0,
                    "wins": 0,
                    "losses": 0,
                    "realized_pnl": "0",
                },
            )
            bucket["total_trades"] = int(str(bucket["total_trades"])) + 1
            if item.status == "OPEN":
                bucket["open_positions"] = int(str(bucket["open_positions"])) + 1
            if item.status == "SETTLED":
                bucket["settled_trades"] = int(str(bucket["settled_trades"])) + 1
                if item.payload.get("win_loss") == "WIN":
                    bucket["wins"] = int(str(bucket["wins"])) + 1
                if item.payload.get("win_loss") == "LOSS":
                    bucket["losses"] = int(str(bucket["losses"])) + 1
                pnl = Decimal(str(bucket["realized_pnl"])) + Decimal(
                    str(item.payload.get("realized_paper_pnl", "0"))
                )
                bucket["realized_pnl"] = str(pnl)
        return {
            "label": "PAPER / SHADOW — NO REAL ORDER",
            "strategy": strategy,
            "summary": summary,
            "buckets": tuple(buckets.values()),
        }

    def exposure_reconciliation(self, *, now: datetime | None = None) -> dict[str, object]:
        """Explain PAPER exposure from raw snapshots, settlement overlays, and windows.

        This is a read-only diagnostic: it does not initialize, migrate, settle, or mutate
        PAPER state.  Raw snapshots are kept separate from public overlay status so stale
        historical ``OPEN`` records with settlement rows remain visible without inflating
        current open exposure.
        """

        if now is None:
            now = datetime.now(UTC)
        require_utc("now", now)
        raw_trades = self._raw_trade_snapshots(limit=100_000)
        settlements = {item.trade_id: item for item in self.settlements()}
        condition_ids = {item.condition_id for item in raw_trades}
        overlays = {
            condition_id: self.identity_overlay(condition_id) for condition_id in condition_ids
        }
        attempts = {
            condition_id: self.settlement_attempt(condition_id) for condition_id in condition_ids
        }
        rows = tuple(
            _reconciliation_row(
                trade=trade,
                settlement=settlements.get(trade.trade_id),
                overlay=overlays.get(trade.condition_id),
                attempt=attempts.get(trade.condition_id),
                now=now,
            )
            for trade in raw_trades
        )
        open_rows = tuple(item for item in rows if item["overlay_status"] == "OPEN")
        directional_open = tuple(
            item for item in open_rows if item["strategy"] == "DIRECTIONAL_EDGE"
        )
        structural_open = tuple(
            item for item in open_rows if item["strategy"] == "STRUCTURAL_ARBITRAGE"
        )
        expired_unsettled = tuple(
            item for item in open_rows if item["window_state"] == "EXPIRED_UNSETTLED"
        )
        unknown_window = tuple(
            item for item in open_rows if item["window_state"] == "UNKNOWN_WINDOW"
        )
        settled_overlay = tuple(item for item in rows if item["settlement_exists"] is True)
        summary = self.summary(now=now)
        calculated_open_cost_basis = sum(
            (Decimal(str(item["cost_basis_usdc"])) for item in open_rows),
            Decimal("0"),
        )
        calculated_open_trade_count = len(open_rows)
        summary_open_cost_basis = Decimal(str(summary.get("open_cost_basis", "0")))
        summary_open_trade_count = int(str(summary.get("open_trade_count", "0")))
        count_matches = calculated_open_trade_count == summary_open_trade_count
        cost_matches = calculated_open_cost_basis == summary_open_cost_basis
        return {
            "label": "PAPER / SHADOW — NO REAL ORDER",
            "status": "RECONCILIATION_OK"
            if count_matches and cost_matches
            else "RECONCILIATION_MISMATCH",
            "generated_at": now.isoformat(),
            "real_order_submission": False,
            "summary": {
                "open_trade_count": summary_open_trade_count,
                "open_cost_basis": str(summary_open_cost_basis),
                "paper_current_equity": summary.get("paper_current_equity"),
                "realized_pnl": summary.get("realized_pnl"),
                "paper_run_id": summary.get("paper_run_id"),
            },
            "calculated": {
                "global_open_trade_count": calculated_open_trade_count,
                "global_open_cost_basis": str(calculated_open_cost_basis),
                "directional_open_count": len(directional_open),
                "directional_open_cost_basis": str(_row_cost_sum(directional_open)),
                "structural_open_count": len(structural_open),
                "structural_open_cost_basis": str(_row_cost_sum(structural_open)),
                "expired_unsettled_count": len(expired_unsettled),
                "expired_unsettled_cost_basis": str(_row_cost_sum(expired_unsettled)),
                "unknown_window_open_count": len(unknown_window),
                "unknown_window_open_cost_basis": str(_row_cost_sum(unknown_window)),
                "settled_overlay_count": len(settled_overlay),
                "raw_snapshot_count": len(rows),
            },
            "matches": {
                "open_trade_count": count_matches,
                "open_cost_basis": cost_matches,
            },
            "difference": {
                "open_trade_count": calculated_open_trade_count - summary_open_trade_count,
                "open_cost_basis": str(calculated_open_cost_basis - summary_open_cost_basis),
            },
            "open_trades": tuple(open_rows),
            "trades": rows,
        }

    def _raw_trade_snapshots(self, *, limit: int = 100_000) -> tuple[PaperTradeSnapshot, ...]:
        if limit < 1:
            raise ValueError("limit must be positive")
        with sqlite3.connect(self._path) as connection:
            rows = connection.execute(
                "SELECT trade_id,decision_id,strategy,asset,horizon,condition_id,side,status,"
                "label,payload_json,observed_at FROM paper_trade_snapshots "
                "ORDER BY observed_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return tuple(_trade_from_row(row) for row in rows)

    def _overlay_trade(self, trade: PaperTradeSnapshot) -> PaperTradeSnapshot:
        settlement = self.settlement_for_trade(trade.trade_id)
        if settlement is None:
            return trade
        payload = dict(trade.payload)
        payload.update(
            {
                "official_winning_side": settlement.official_winning_side,
                "settlement_source_kind": settlement.settlement_source_kind,
                "settlement_source": settlement.settlement_source,
                "official_resolved_at": settlement.official_resolved_at.isoformat()
                if settlement.official_resolved_at is not None
                else None,
                "official_resolution_observed_at": (
                    settlement.official_resolution_observed_at.isoformat()
                ),
                "settled_at": settlement.settled_at.isoformat(),
                "filled_shares": str(settlement.filled_shares),
                "cost_basis_usdc": str(settlement.cost_basis_usdc),
                "payout_usdc": str(settlement.payout_usdc),
                "realized_paper_pnl": str(settlement.realized_paper_pnl),
                "win_loss": settlement.win_loss,
                "evidence_hash": settlement.evidence_hash,
                "position_status": "SETTLED",
            }
        )
        return PaperTradeSnapshot(
            trade.trade_id,
            trade.decision_id,
            trade.strategy,
            trade.asset,
            trade.horizon,
            trade.condition_id,
            trade.side,
            "SETTLED",
            trade.label,
            payload,
            trade.observed_at,
        )

    @property
    def path(self) -> Path:
        return self._path


def _trade_from_row(row: tuple[object, ...]) -> PaperTradeSnapshot:
    payload = json.loads(str(row[9]))
    if not isinstance(payload, dict):
        raise RuntimeError("paper trade payload is not an object")
    return PaperTradeSnapshot(
        str(row[0]),
        str(row[1]),
        str(row[2]),
        str(row[3]),
        str(row[4]),
        str(row[5]),
        str(row[6]),
        str(row[7]),
        str(row[8]),
        payload,
        datetime.fromisoformat(str(row[10])),
    )


def _abstain_from_row(row: tuple[object, ...]) -> PaperAbstainRecord:
    payload = json.loads(str(row[6]))
    if not isinstance(payload, dict):
        raise RuntimeError("paper abstain payload is not an object")
    return PaperAbstainRecord(
        str(row[0]),
        str(row[1]),
        str(row[2]),
        str(row[3]),
        str(row[4]),
        str(row[5]),
        payload,
        datetime.fromisoformat(str(row[7])),
    )


def _settlement_from_row(row: tuple[object, ...]) -> PaperTradeSettlement:
    payload = json.loads(str(row[16]))
    if not isinstance(payload, dict):
        raise RuntimeError("paper settlement payload is not an object")
    return PaperTradeSettlement(
        str(row[0]),
        str(row[1]),
        str(row[2]),
        str(row[3]),
        str(row[4]),
        str(row[5]),
        str(row[6]),
        None if row[7] is None else datetime.fromisoformat(str(row[7])),
        datetime.fromisoformat(str(row[8])),
        datetime.fromisoformat(str(row[9])),
        Decimal(str(row[10])),
        Decimal(str(row[11])),
        Decimal(str(row[12])),
        Decimal(str(row[13])),
        str(row[14]),
        str(row[15]),
        payload,
    )


def _identity_overlay_from_row(row: tuple[object, ...]) -> PaperTradeIdentityOverlay:
    tokens = json.loads(str(row[7]))
    payload = json.loads(str(row[14]))
    if not isinstance(tokens, dict) or not isinstance(payload, dict):
        raise RuntimeError("paper identity overlay payload is not an object")
    return PaperTradeIdentityOverlay(
        condition_id=str(row[0]),
        status=str(row[1]),
        market_id=None if row[2] is None else str(row[2]),
        asset=str(row[3]),
        horizon=str(row[4]),
        window_start=None if row[5] is None else datetime.fromisoformat(str(row[5])),
        window_end=None if row[6] is None else datetime.fromisoformat(str(row[6])),
        outcome_tokens=tokens,
        source_kind=str(row[8]),
        source=str(row[9]),
        retrieved_at=datetime.fromisoformat(str(row[10])),
        verified_at=datetime.fromisoformat(str(row[11])),
        evidence_hash=str(row[12]),
        blocker_reason=None if row[13] is None else str(row[13]),
        payload=payload,
    )


def _settlement_attempt_from_row(
    row: tuple[object, ...],
) -> PaperSettlementConditionAttempt:
    payload = json.loads(str(row[8]))
    if not isinstance(payload, dict):
        raise RuntimeError("paper settlement attempt payload is not an object")
    return PaperSettlementConditionAttempt(
        condition_id=str(row[0]),
        state=str(row[1]),
        last_attempt_at=None if row[2] is None else datetime.fromisoformat(str(row[2])),
        next_attempt_at=None if row[3] is None else datetime.fromisoformat(str(row[3])),
        attempt_count=int(str(row[4])),
        last_reason=None if row[5] is None else str(row[5]),
        last_error=None if row[6] is None else str(row[6]),
        last_successful_settlement_at=None
        if row[7] is None
        else datetime.fromisoformat(str(row[7])),
        payload=payload,
    )


def _settlement_resolver_version(raw_payload: str) -> str | None:
    try:
        payload = json.loads(raw_payload)
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict):
        return None
    value = payload.get("resolver_version")
    return value if isinstance(value, str) else None


def _corpus_label_task_from_row(row: tuple[object, ...]) -> PaperCorpusLabelTask:
    payload = json.loads(str(row[7]))
    if not isinstance(payload, dict):
        raise RuntimeError("paper corpus label task payload is not an object")
    return PaperCorpusLabelTask(
        condition_id=str(row[0]),
        evidence_hash=str(row[1]),
        state=str(row[2]),
        last_attempt_at=None if row[3] is None else datetime.fromisoformat(str(row[3])),
        next_attempt_at=None if row[4] is None else datetime.fromisoformat(str(row[4])),
        attempt_count=int(str(row[5])),
        last_reason=None if row[6] is None else str(row[6]),
        payload=payload,
    )


def _labels_per_minute_observed_window(row: tuple[object, ...] | None) -> str | None:
    if row is None or row[0] is None or row[1] is None:
        return None
    try:
        first = datetime.fromisoformat(str(row[0]))
        last = datetime.fromisoformat(str(row[1]))
    except ValueError:
        return None
    labeled = int(str(row[2] or 0))
    elapsed_minutes = max((last - first).total_seconds() / 60.0, 0.0)
    if elapsed_minutes <= 0:
        return None
    return str(labeled / elapsed_minutes)


def _run_metadata_from_row(row: tuple[object, ...]) -> PaperRunMetadata:
    payload = json.loads(str(row[4]))
    if not isinstance(payload, dict):
        raise RuntimeError("paper run metadata payload is not an object")
    return PaperRunMetadata(
        paper_run_id=str(row[0]),
        initial_equity_usdc=Decimal(str(row[1])),
        started_at=datetime.fromisoformat(str(row[2])),
        archive_path=None if row[3] is None else str(row[3]),
        payload=payload,
    )


def _settlement_timestamps_by_trade_id(path: Path) -> dict[str, datetime]:
    if not path.exists():
        return {}
    try:
        with sqlite3.connect(path) as connection:
            rows = connection.execute(
                "SELECT trade_id, settled_at FROM paper_trade_settlements"
            ).fetchall()
    except sqlite3.OperationalError:
        return {}
    out: dict[str, datetime] = {}
    for trade_id, raw_ts in rows:
        parsed = _payload_datetime(raw_ts)
        if parsed is not None:
            out[str(trade_id)] = parsed
    return out


def _migrate_paper_trade_snapshots(connection: sqlite3.Connection) -> None:
    """Idempotent additive migration for separate decision/submit/fill timestamps (F05)."""

    columns = connection.execute("PRAGMA table_info(paper_trade_snapshots)").fetchall()
    existing = {str(row[1]) for row in columns}
    if not existing:
        return
    for col_name in ("decision_at", "submitted_at", "filled_at"):
        if col_name not in existing:
            connection.execute(f"ALTER TABLE paper_trade_snapshots ADD COLUMN {col_name} TEXT")


def _migrate_paper_trade_settlements(connection: sqlite3.Connection) -> None:
    columns = connection.execute("PRAGMA table_info(paper_trade_settlements)").fetchall()
    by_name = {str(row[1]): row for row in columns}
    if not by_name:
        return
    resolved_at_notnull = int(by_name["official_resolved_at"][3])
    if "official_resolution_observed_at" in by_name and resolved_at_notnull == 0:
        return
    connection.execute("ALTER TABLE paper_trade_settlements RENAME TO paper_trade_settlements_old")
    connection.execute(
        """
        CREATE TABLE paper_trade_settlements (
            settlement_id TEXT PRIMARY KEY,
            trade_id TEXT NOT NULL UNIQUE,
            condition_id TEXT NOT NULL,
            official_winning_side TEXT NOT NULL,
            selected_side TEXT NOT NULL,
            settlement_source_kind TEXT NOT NULL,
            settlement_source TEXT NOT NULL,
            official_resolved_at TEXT,
            official_resolution_observed_at TEXT NOT NULL,
            settled_at TEXT NOT NULL,
            filled_shares TEXT NOT NULL,
            cost_basis_usdc TEXT NOT NULL,
            payout_usdc TEXT NOT NULL,
            realized_paper_pnl TEXT NOT NULL,
            win_loss TEXT NOT NULL,
            evidence_hash TEXT NOT NULL,
            payload_json TEXT NOT NULL
        )
        """
    )
    if "official_resolution_observed_at" in by_name:
        connection.execute(
            """
            INSERT INTO paper_trade_settlements
            SELECT settlement_id,trade_id,condition_id,official_winning_side,selected_side,
                   settlement_source_kind,settlement_source,official_resolved_at,
                   official_resolution_observed_at,settled_at,filled_shares,cost_basis_usdc,
                   payout_usdc,realized_paper_pnl,win_loss,evidence_hash,payload_json
            FROM paper_trade_settlements_old
            """
        )
    else:
        connection.execute(
            """
            INSERT INTO paper_trade_settlements
            SELECT settlement_id,trade_id,condition_id,official_winning_side,selected_side,
                   settlement_source_kind,settlement_source,official_resolved_at,
                   official_resolved_at,settled_at,filled_shares,cost_basis_usdc,
                   payout_usdc,realized_paper_pnl,win_loss,evidence_hash,payload_json
            FROM paper_trade_settlements_old
            """
        )
    connection.execute("DROP TABLE paper_trade_settlements_old")


def _current_losing_streak(trades: tuple[PaperTradeSnapshot, ...]) -> int:
    streak = 0
    for item in sorted(trades, key=lambda trade: trade.observed_at, reverse=True):
        outcome = item.payload.get("win_loss")
        if outcome == "LOSS":
            streak += 1
            continue
        if outcome == "WIN":
            break
    return streak


def _maximum_drawdown(trades: tuple[PaperTradeSnapshot, ...]) -> Decimal:
    equity = peak = maximum = Decimal("0")
    settled = sorted(
        (item for item in trades if item.status == "SETTLED"),
        key=lambda trade: str(trade.payload.get("settled_at", trade.observed_at.isoformat())),
    )
    for item in settled:
        equity += Decimal(str(item.payload.get("realized_paper_pnl", "0")))
        peak = max(peak, equity)
        maximum = max(maximum, peak - equity)
    return maximum


def _capital_basis(trade: PaperTradeSnapshot) -> Decimal:
    raw = trade.payload.get("cost_basis_usdc")
    if raw is None:
        raw = trade.payload.get("stake")
    if raw is None:
        raw = trade.payload.get("cost_basis")
    return Decimal(str(raw if raw is not None else "0"))


def _row_cost_sum(rows: tuple[Mapping[str, object], ...]) -> Decimal:
    return sum((Decimal(str(item["cost_basis_usdc"])) for item in rows), Decimal("0"))


def _reconciliation_row(
    *,
    trade: PaperTradeSnapshot,
    settlement: PaperTradeSettlement | None,
    overlay: PaperTradeIdentityOverlay | None,
    attempt: PaperSettlementConditionAttempt | None,
    now: datetime,
) -> dict[str, object]:
    overlay_status = "SETTLED" if settlement is not None else trade.status
    window_start = _effective_window_start(trade, overlay)
    window_end = _effective_window_end(trade, overlay)
    cost_basis = settlement.cost_basis_usdc if settlement is not None else _capital_basis(trade)
    window_state = _window_state(overlay_status, window_end, now)
    return {
        "trade_id": trade.trade_id,
        "strategy": trade.strategy,
        "asset": trade.asset,
        "horizon": trade.horizon,
        "condition_id": trade.condition_id,
        "side": trade.side,
        "raw_status": trade.status,
        "overlay_status": overlay_status,
        "settlement_exists": settlement is not None,
        "cost_basis_usdc": str(cost_basis),
        "stake": None if trade.payload.get("stake") is None else str(trade.payload.get("stake")),
        "window_start": window_start.isoformat() if window_start is not None else None,
        "window_end": window_end.isoformat() if window_end is not None else None,
        "window_state": window_state,
        "settlement_attempt_state": attempt.state if attempt is not None else None,
        "last_attempt_reason": attempt.last_reason if attempt is not None else None,
        "last_successful_settlement_at": (
            attempt.last_successful_settlement_at.isoformat()
            if attempt is not None and attempt.last_successful_settlement_at is not None
            else None
        ),
        "paper_run_id": trade.payload.get("paper_run_id"),
        "observed_at": trade.observed_at.isoformat(),
        "settled_at": settlement.settled_at.isoformat() if settlement is not None else None,
        "exposure_bucket": _exposure_bucket(
            strategy=trade.strategy,
            raw_status=trade.status,
            overlay_status=overlay_status,
            window_state=window_state,
        ),
    }


def _window_state(overlay_status: str, window_end: datetime | None, now: datetime) -> str:
    if overlay_status == "SETTLED":
        return "SETTLED"
    if overlay_status != "OPEN":
        return "NOT_OPEN"
    if window_end is None:
        return "UNKNOWN_WINDOW"
    if window_end <= now:
        return "EXPIRED_UNSETTLED"
    return "ACTIVE"


def _exposure_bucket(
    *,
    strategy: str,
    raw_status: str,
    overlay_status: str,
    window_state: str,
) -> str:
    if overlay_status == "SETTLED":
        if raw_status == "OPEN":
            return "legacy_stale_open_snapshot"
        return "settled_overlay"
    if overlay_status != "OPEN":
        return "not_open"
    if window_state == "UNKNOWN_WINDOW":
        return "unknown_window_open"
    if window_state == "EXPIRED_UNSETTLED":
        return "expired_unsettled"
    if strategy == "DIRECTIONAL_EDGE":
        return "directional_open"
    if strategy == "STRUCTURAL_ARBITRAGE":
        return "structural_open"
    return "other_open"


def _payload_datetime(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(UTC)
    except ValueError:
        return None


def _effective_window_end(
    trade: PaperTradeSnapshot, overlay: PaperTradeIdentityOverlay | None
) -> datetime | None:
    return _payload_datetime(trade.payload.get("window_end")) or (
        overlay.window_end if overlay is not None and overlay.status == "RECOVERED" else None
    )


def _effective_window_start(
    trade: PaperTradeSnapshot, overlay: PaperTradeIdentityOverlay | None
) -> datetime | None:
    return _payload_datetime(trade.payload.get("window_start")) or (
        overlay.window_start if overlay is not None and overlay.status == "RECOVERED" else None
    )


def _jsonable(value: object) -> object:
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, dict):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [_jsonable(item) for item in value]
    return value


def _execution_plan_signature(
    plan_obj: object,
) -> (
    tuple[
        str,
        str,
        str,
        tuple[tuple[str, str, str, str, str, str, Decimal, Decimal], ...],
    ]
    | None
):
    if not isinstance(plan_obj, Mapping):
        return None
    normalized = _jsonable(dict(plan_obj))
    if not isinstance(normalized, dict):
        return None
    decision_id = str(normalized.get("decision_id", ""))
    risk_decision_id = str(normalized.get("risk_decision_id", ""))
    mode = str(normalized.get("mode", ""))
    intents_raw = normalized.get("intents")
    intents_sig: list[tuple[str, str, str, str, str, str, Decimal, Decimal]] = []
    if isinstance(intents_raw, list):
        for item in intents_raw:
            if not isinstance(item, dict):
                continue
            try:
                qty = Decimal(str(item.get("quantity", "0")))
                px = Decimal(str(item.get("limit_price", "0")))
            except Exception:
                return None
            intents_sig.append(
                (
                    str(item.get("client_order_id", "")),
                    str(item.get("candidate_id", "")),
                    str(item.get("strategy", "")),
                    str(item.get("market_id", "")),
                    str(item.get("token_id", "")),
                    str(item.get("side", "")),
                    qty,
                    px,
                )
            )
    return (decision_id, risk_decision_id, mode, tuple(intents_sig))


def _parse_strict_decimal(name: str, raw: object) -> Decimal:
    if isinstance(raw, bool):
        raise ValueError(f"invalid trade payload {name}: boolean is not a decimal")
    try:
        value = raw if isinstance(raw, Decimal) else Decimal(str(raw))
    except Exception as exc:
        raise ValueError(f"invalid trade payload {name}: {raw!r}") from exc
    if not value.is_finite():
        raise ValueError(f"invalid trade payload {name}: must be finite")
    return value


def _verify_trade_payload_against_execution_payload(
    execution_payload: Mapping[str, object],
    *,
    strategy: str,
    condition_id: str,
    side: str,
    trade_payload: Mapping[str, object],
    idempotency_key: str,
    status: str | None = None,
) -> tuple[Decimal, Decimal] | None:
    """Fail closed when trade_payload economics/identity conflict with authoritative execution.

    Returns ``(expected_shares, canonical_cost_basis_usdc)`` when canonical fills are present.
    """

    for non_null_key in (
        "shares",
        "filled_shares",
        "up_shares",
        "down_shares",
        "stake",
        "cost_basis_usdc",
        "cost_basis",
        "fee",
    ):
        if non_null_key in trade_payload and trade_payload[non_null_key] is None:
            raise ValueError(
                f"invalid trade payload {non_null_key}: None is not allowed "
                f"for idempotency_key={idempotency_key!r}"
            )

    normalized_exec = _jsonable(dict(execution_payload))
    if not isinstance(normalized_exec, dict):
        if status is not None and status.upper() == "OPEN":
            raise ValueError(
                f"OPEN trade snapshot missing canonical execution payload "
                f"for idempotency_key={idempotency_key!r}"
            )
        return None
    plan_obj = normalized_exec.get("plan")
    if isinstance(plan_obj, dict):
        intents_raw = plan_obj.get("intents")
        if isinstance(intents_raw, list) and intents_raw:
            intent_strategies = {
                str(item.get("strategy"))
                for item in intents_raw
                if isinstance(item, dict) and item.get("strategy") is not None
            }
            if intent_strategies and intent_strategies != {strategy}:
                raise ValueError(
                    f"conflicting trade payload strategy={strategy!r} for "
                    f"idempotency_key={idempotency_key!r}"
                )
            intent_markets = {
                str(item.get("market_id"))
                for item in intents_raw
                if isinstance(item, dict) and item.get("market_id") is not None
            }
            payload_market = trade_payload.get("market_id")
            if (
                payload_market is not None
                and intent_markets
                and str(payload_market) not in intent_markets
            ):
                raise ValueError(
                    f"conflicting trade payload market_id={payload_market!r} for "
                    f"idempotency_key={idempotency_key!r}"
                )

    payload_cond = trade_payload.get("condition_id")
    if payload_cond is not None and str(payload_cond) != condition_id:
        raise ValueError(
            f"conflicting trade payload condition_id={payload_cond!r} != {condition_id!r} "
            f"for idempotency_key={idempotency_key!r}"
        )
    payload_side = trade_payload.get("side")
    if payload_side is not None and str(payload_side) != side:
        raise ValueError(
            f"conflicting trade payload side={payload_side!r} != {side!r} "
            f"for idempotency_key={idempotency_key!r}"
        )

    result_obj = normalized_exec.get("result")
    if not isinstance(result_obj, dict):
        if status is not None and status.upper() == "OPEN":
            raise ValueError(
                f"OPEN trade snapshot missing canonical execution result "
                f"for idempotency_key={idempotency_key!r}"
            )
        return None
    fills_raw = result_obj.get("fills")
    if not isinstance(fills_raw, list):
        if status is not None and status.upper() == "OPEN":
            raise ValueError(
                f"OPEN trade snapshot missing canonical execution fills "
                f"for idempotency_key={idempotency_key!r}"
            )
        return None

    parsed_fills: list[tuple[Decimal, Decimal, Decimal]] = []
    for item in fills_raw:
        if not isinstance(item, dict):
            continue
        qty = _parse_strict_decimal("fill.quantity", item.get("quantity"))
        px = _parse_strict_decimal("fill.price", item.get("price"))
        fee = _parse_strict_decimal("fill.fee", item.get("fee"))
        parsed_fills.append((qty, px, fee))

    zero = Decimal("0")
    qty_tol = Decimal("1e-9")
    cost_tol = Decimal("1e-6")

    if not parsed_fills:
        expected_shares = zero
    elif len(parsed_fills) == 1:
        expected_shares = parsed_fills[0][0]
    else:
        first_qty = parsed_fills[0][0]
        if all(abs(item[0] - first_qty) <= qty_tol for item in parsed_fills):
            expected_shares = first_qty
        else:
            expected_shares = sum((item[0] for item in parsed_fills), zero)

    for share_key in ("shares", "filled_shares"):
        if share_key in trade_payload and trade_payload[share_key] is not None:
            reported_shares = _parse_strict_decimal(share_key, trade_payload[share_key])
            if abs(reported_shares - expected_shares) > qty_tol:
                raise ValueError(
                    f"conflicting trade payload {share_key}={reported_shares} != "
                    f"executed shares={expected_shares} for idempotency_key={idempotency_key!r}"
                )

    if len(parsed_fills) == 2:
        for leg_idx, leg_key in ((0, "up_shares"), (1, "down_shares")):
            if leg_key in trade_payload and trade_payload[leg_key] is not None:
                leg_shares = _parse_strict_decimal(leg_key, trade_payload[leg_key])
                if abs(leg_shares - parsed_fills[leg_idx][0]) > qty_tol:
                    raise ValueError(
                        f"conflicting trade payload {leg_key}={leg_shares} != "
                        f"executed leg shares={parsed_fills[leg_idx][0]} "
                        f"for idempotency_key={idempotency_key!r}"
                    )

    gross = sum((qty * px for qty, px, _ in parsed_fills), zero)
    total_fee = sum((fee for _, _, fee in parsed_fills), zero)
    direct_fill_cost = gross + total_fee

    if "fee" in trade_payload and trade_payload["fee"] is not None:
        reported_fee = _parse_strict_decimal("fee", trade_payload["fee"])
        if abs(reported_fee - total_fee) > cost_tol:
            raise ValueError(
                f"conflicting trade payload fee={reported_fee} != executed fee={total_fee} "
                f"for idempotency_key={idempotency_key!r}"
            )

    cost_values: list[tuple[str, Decimal]] = []
    for cost_key in ("stake", "cost_basis_usdc", "cost_basis"):
        if cost_key in trade_payload and trade_payload[cost_key] is not None:
            parsed_cost = _parse_strict_decimal(cost_key, trade_payload[cost_key])
            if parsed_cost < zero:
                raise ValueError(
                    f"conflicting negative trade payload {cost_key}={parsed_cost} "
                    f"for idempotency_key={idempotency_key!r}"
                )
            cost_values.append((cost_key, parsed_cost))

    if not parsed_fills:
        if status is not None and status.upper() == "OPEN":
            raise ValueError(
                f"OPEN trade snapshot has no canonical fills "
                f"for idempotency_key={idempotency_key!r}"
            )
        if cost_values:
            first_cost_key, agreed_cost = cost_values[0]
            if abs(agreed_cost) > cost_tol:
                raise ValueError(
                    f"conflicting trade payload {first_cost_key}={agreed_cost} for unfilled "
                    f"execution idempotency_key={idempotency_key!r}"
                )
        return (zero, zero)

    if not cost_values:
        if direct_fill_cost <= zero and status is not None and status.upper() == "OPEN":
            raise ValueError(
                f"OPEN trade snapshot derived non-positive canonical cost={direct_fill_cost} "
                f"for idempotency_key={idempotency_key!r}"
            )
        return (expected_shares, direct_fill_cost)

    first_cost_key, agreed_cost = cost_values[0]
    for other_key, other_val in cost_values[1:]:
        if abs(other_val - agreed_cost) > cost_tol:
            raise ValueError(
                f"conflicting trade payload {first_cost_key}={agreed_cost} != "
                f"{other_key}={other_val} for idempotency_key={idempotency_key!r}"
            )

    if "executable_cost" in trade_payload and trade_payload["executable_cost"] is not None:
        exec_cost = _parse_strict_decimal("executable_cost", trade_payload["executable_cost"])
        expected_buffered = exec_cost * expected_shares
        max_allowed = (
            direct_fill_cost
            + gross * Decimal("0.002")
            + total_fee * Decimal("0.10")
            + cost_tol
        )
        if (
            abs(agreed_cost - expected_buffered) > cost_tol
            or agreed_cost < direct_fill_cost - cost_tol
            or agreed_cost > max_allowed
        ):
            raise ValueError(
                f"conflicting trade payload {first_cost_key}={agreed_cost} vs "
                f"executed cost={direct_fill_cost} for idempotency_key={idempotency_key!r}"
            )
    elif "slippage" in trade_payload and trade_payload["slippage"] is not None:
        slippage = _parse_strict_decimal("slippage", trade_payload["slippage"])
        max_slippage = gross * Decimal("0.002") + cost_tol
        max_allowed = direct_fill_cost + slippage + total_fee * Decimal("0.05") + cost_tol
        if (
            slippage < zero
            or slippage > max_slippage
            or agreed_cost < direct_fill_cost - cost_tol
            or agreed_cost > max_allowed
        ):
            raise ValueError(
                f"conflicting trade payload {first_cost_key}={agreed_cost} vs "
                f"executed cost={direct_fill_cost} for idempotency_key={idempotency_key!r}"
            )
    else:
        if abs(agreed_cost - direct_fill_cost) > cost_tol:
            raise ValueError(
                f"conflicting trade payload {first_cost_key}={agreed_cost} != "
                f"executed cost={direct_fill_cost} for idempotency_key={idempotency_key!r}"
            )

    if agreed_cost <= zero and status is not None and status.upper() == "OPEN":
        raise ValueError(
            f"OPEN trade snapshot requires positive cost basis "
            f"for idempotency_key={idempotency_key!r}"
        )
    return (expected_shares, agreed_cost)


def _verify_matching_trade_payload_economics(
    stored_payload: Mapping[str, object],
    incoming_payload: Mapping[str, object],
    *,
    trade_id: str,
) -> None:
    """Fail closed when duplicate retry passes conflicting shares/stake/cost_basis."""

    tol = Decimal("1e-6")
    for key in ("shares", "filled_shares", "stake", "cost_basis_usdc", "cost_basis", "fee"):
        if (
            key in stored_payload
            and stored_payload[key] is not None
            and key in incoming_payload
            and incoming_payload[key] is not None
        ):
            stored_val = _parse_strict_decimal(key, stored_payload[key])
            incoming_val = _parse_strict_decimal(key, incoming_payload[key])
            if abs(stored_val - incoming_val) > tol:
                raise ValueError(
                    f"conflicting retry trade payload {key}={incoming_val} != "
                    f"stored {key}={stored_val} for trade_id={trade_id!r}"
                )
