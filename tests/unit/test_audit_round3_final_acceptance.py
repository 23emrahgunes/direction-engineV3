"""Round 3 final acceptance regression suite for Stage 1-5 audit remediation.

Covers all 6 Round-3 acceptance items:
1. F17: Top-level chainlink_api_key in raw WS auth frame + fatal classification of missing/invalid
   provider or key errors (never retried as generic NETWORK errors).
2. CI reset fix: Verified alongside tests/unit/test_clean_paper_reset.py (non-root ubuntu-latest
   runner privilege isolation + root chown behavior).
3. F01: Real PublicTransport.resilient_websocket_json reconnect propagation into
   BinanceExternalCollector._run_spot_depth so stale books are immediately reset out of
   SYNCHRONIZED until the new session completes snapshot + delta validation.
4. F15: Condition-level total retry budget preserved across rotating evidence_hash values.
5. F03: Burn-in evidence scope — actual (window_end - decision_at) checkpoint timing check,
   independent unique condition count separated from trade count, and explicit paper_run_id scope.
6. Follow-ups:
   - 6A: Multi-step Kelly budget convergence after depth re-pricing (never exceeds max_budget_usdc).
   - 6B: Legacy orphan paper_executions row rejects conflicting retries fail-closed while allowing
         exact idempotent snapshot repair.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Mapping
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import aiohttp
import pytest

from direction_engine_v3.adapters.chainlink.polybolt import (
    PolyBoltCredentials,
    parse_polybolt_control_frame,
    polybolt_auth_frame,
    polybolt_reconnect_decision,
)
from direction_engine_v3.adapters.public_transport import PublicTransport
from direction_engine_v3.domain import (
    Asset,
    ExecutionPlan,
    Horizon,
    OrderIntent,
    OrderSide,
    StrategyKind,
    TimeInForce,
    TradingMode,
)
from direction_engine_v3.evaluation import (
    FiveMinBurnInPolicy,
    render_5m_burn_in_markdown,
    run_5m_burn_in_audit,
)
from direction_engine_v3.execution import PaperFillEvidence, PaperGateway
from direction_engine_v3.features import DIRECTIONAL_FEATURE_SCHEMA_V2, ExternalTemporalState
from direction_engine_v3.market_data import RetryPolicy
from direction_engine_v3.market_data.binance_runtime import BinanceExternalCollector
from direction_engine_v3.market_data.official_runtime import ChainlinkTwapCollector
from direction_engine_v3.models import (
    ModelExecutionPermission,
    ModelGovernanceState,
    ModelPromotionRecord,
    save_promotion_record,
)
from direction_engine_v3.settlement import (
    DirectionalCheckpointLabeler,
    OfficialSettlementResult,
    OfficialSettlementStatus,
)
from direction_engine_v3.storage import (
    SQLiteDirectionalCorpusRepository,
    SQLitePaperRepository,
)
from tests.unit.test_audit_round2_remediation import (
    OBS_TIME,
    _book,
    _make_daemon,
    _state,
    _SteppingClock,
)

T0 = datetime(2026, 11, 30, 12, 0, 0, tzinfo=UTC)


class _ManualClock:
    def __init__(self, now: datetime) -> None:
        self._now = now
        self._mono = 1_000_000_000

    def advance(self, delta: timedelta) -> datetime:
        self._now = self._now + delta
        self._mono += int(delta.total_seconds() * 1_000_000_000)
        return self._now

    def utc_now(self) -> datetime:
        return self._now

    def monotonic_ns(self) -> int:
        self._mono += 1_000_000
        return self._mono


# ---------------------------------------------------------------------------
# 1. F17: Top-level chainlink_api_key & fatal non-network error classification
# ---------------------------------------------------------------------------


def test_f17_auth_frame_places_chainlink_api_key_at_top_level() -> None:
    creds = PolyBoltCredentials(
        api_key="clob-key",
        secret="clob-secret",
        passphrase="clob-pass",
        chainlink_api_key="cl-top-secret-key",
    )
    frame = polybolt_auth_frame(creds, rid="auth-1")
    assert frame == {
        "op": "auth",
        "rid": "auth-1",
        "auth": {
            "apiKey": "clob-key",
            "secret": "clob-secret",
            "passphrase": "clob-pass",
        },
        "chainlink_api_key": "cl-top-secret-key",
    }
    assert isinstance(frame["auth"], dict)
    assert "chainlink_api_key" not in frame["auth"]
    assert "cl-top-secret-key" not in repr(creds)
    assert "cl-top-secret-key" not in str(creds)


@pytest.mark.parametrize(
    "error_code",
    [
        "provider_required",
        "missing_provider",
        "invalid_provider",
        "unsupported_provider",
        "chainlink_api_key_required",
        "missing_chainlink_api_key",
        "invalid_chainlink_api_key",
        "missing_api_key",
        "invalid_api_key",
        "invalid_filter",
        "invalid_subscription",
        "bad_request",
    ],
)
def test_f17_missing_provider_or_key_errors_are_fatal_never_network_retry(
    error_code: str,
) -> None:
    ctrl = parse_polybolt_control_frame(
        {"op": "error", "rid": "s1", "code": error_code, "message": f"bad {error_code}"}
    )
    assert ctrl is not None
    assert ctrl.op == "error"
    assert ctrl.fatal is True
    assert ctrl.retry_fresh_connection is False

    decision = polybolt_reconnect_decision(None, error_code=error_code, attempt=0, jitter_ratio=0.5)
    assert decision.fatal is True
    assert decision.should_reconnect is False
    assert decision.delay_seconds == 0.0
    assert "NETWORK" not in decision.reason

    # Genuine network drop (no error_code, 1006/None) remains retryable
    net = polybolt_reconnect_decision(1006, error_code=None, attempt=0, jitter_ratio=0.5)
    assert net.fatal is False
    assert net.should_reconnect is True
    assert "1006" in net.reason


def test_f17_collector_halts_without_retry_on_provider_or_key_error() -> None:
    class _ErrorRunner:
        def __init__(self) -> None:
            self.calls = 0

        async def stream_twap_messages(
            self,
            assets: tuple[Asset, ...],
            *,
            stop_event: asyncio.Event,
            window_seconds: int = 60,
        ) -> AsyncIterator[Mapping[str, object]]:
            del assets, stop_event, window_seconds
            self.calls += 1
            yield {
                "op": "error",
                "rid": "s1",
                "code": "provider_required",
                "message": "filter.provider is required",
            }

    async def _run() -> None:
        runner = _ErrorRunner()
        collector = ChainlinkTwapCollector(
            transport=SimpleNamespace(),  # type: ignore[arg-type]
            clock=_ManualClock(T0),  # type: ignore[arg-type]
            assets=(Asset.BTC,),
            provider_mode="polybolt",
            polybolt_runner=runner,  # type: ignore[arg-type]
        )
        stop = asyncio.Event()
        await collector.run(stop)
        assert runner.calls == 1
        snap = collector.status()
        assert snap.subscription_status == "CONFIG_FATAL"
        assert "POLYBOLT_CONFIG_FATAL:provider_required" in str(snap.last_error)

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 3. F01: Real transport reconnect propagation to BinanceLocalOrderBook
# ---------------------------------------------------------------------------


def test_f01_transport_reconnect_resets_binance_local_book_before_new_session_verified() -> None:
    class _ReconnectingPublicTransport(PublicTransport):
        def __init__(self) -> None:
            super().__init__(timeout_seconds=5.0)
            self.ws_sessions = 0
            self.rest_calls = 0
            self.session1_synced = asyncio.Event()
            self.allow_session1_drop = asyncio.Event()
            self.session2_opening = asyncio.Event()
            self.allow_session2_emit = asyncio.Event()
            self.session2_done = asyncio.Event()

        async def get_json(
            self, url: str, *, params: Mapping[str, str] | None = None
        ) -> object:
            del url, params
            self.rest_calls += 1
            if self.rest_calls == 1:
                return {
                    "lastUpdateId": 100,
                    "bids": [["90000.00", "2.0"]],
                    "asks": [["90001.00", "2.0"]],
                }
            return {
                "lastUpdateId": 200,
                "bids": [["91000.00", "3.0"]],
                "asks": [["91001.00", "3.0"]],
            }

        async def websocket_json(
            self,
            url: str,
            *,
            subscription: Mapping[str, object] | None = None,
            text_heartbeat_seconds: float | None = None,
        ) -> AsyncIterator[object]:
            del url, subscription, text_heartbeat_seconds
            self.ws_sessions += 1
            if self.ws_sessions == 1:
                yield {
                    "e": "depthUpdate",
                    "E": int(T0.timestamp() * 1000),
                    "s": "BTCUSDT",
                    "U": 101,
                    "u": 101,
                    "b": [["90000.50", "1.5"]],
                    "a": [["90001.50", "1.5"]],
                }
                self.session1_synced.set()
                await self.allow_session1_drop.wait()
                raise aiohttp.ClientConnectionError("simulated transport disconnect")

            self.session2_opening.set()
            await self.allow_session2_emit.wait()
            yield {
                "e": "depthUpdate",
                "E": int((T0 + timedelta(seconds=2)).timestamp() * 1000),
                "s": "BTCUSDT",
                "U": 201,
                "u": 201,
                "b": [["91000.50", "2.5"]],
                "a": [["91001.50", "2.5"]],
            }
            self.session2_done.set()
            await asyncio.sleep(0.5)

    async def _run() -> None:
        transport = _ReconnectingPublicTransport()
        clock = _ManualClock(T0)
        state = ExternalTemporalState(max_age=timedelta(minutes=5))
        collector = BinanceExternalCollector(
            transport=transport,
            clock=clock,  # type: ignore[arg-type]
            feature_state=state,
            assets=(Asset.BTC,),
            retry_policy=RetryPolicy(
                max_attempts=4, initial_delay_seconds=0.01, maximum_delay_seconds=0.02
            ),
        )
        stop = asyncio.Event()
        task = asyncio.create_task(collector._run_spot_depth(Asset.BTC, stop))
        try:
            await asyncio.wait_for(transport.session1_synced.wait(), timeout=2.0)
            # Wait briefly for bootstrap_local_book after delta 101
            for _ in range(50):
                if collector.local_book(Asset.BTC).is_synchronized:
                    break
                await asyncio.sleep(0.01)
            assert collector.local_book(Asset.BTC).state == "SYNCHRONIZED"
            assert collector.local_book(Asset.BTC).last_update_id == 101

            # Trigger real internal transport disconnect inside resilient_websocket_json
            transport.allow_session1_drop.set()
            await asyncio.wait_for(transport.session2_opening.wait(), timeout=2.0)

            # BEFORE session 2 validates a new snapshot+delta, book MUST NOT be SYNCHRONIZED!
            assert collector.local_book(Asset.BTC).is_synchronized is False
            assert collector.local_book(Asset.BTC).state == "RESYNC_REQUIRED"
            assert collector.local_book(Asset.BTC).state != "SYNCHRONIZED"
            assert collector.local_book(Asset.BTC).resync_count >= 1
            assert collector.status()["BTC"]["book_state"] == "RESYNC_REQUIRED"

            # Now allow session 2 to emit delta 201 and bootstrap fresh snapshot 200
            clock.advance(timedelta(seconds=2))
            transport.allow_session2_emit.set()
            await asyncio.wait_for(transport.session2_done.wait(), timeout=2.0)
            for _ in range(50):
                if (
                    collector.local_book(Asset.BTC).is_synchronized
                    and collector.local_book(Asset.BTC).last_update_id == 201
                ):
                    break
                await asyncio.sleep(0.01)
            assert collector.local_book(Asset.BTC).state == "SYNCHRONIZED"
            assert collector.local_book(Asset.BTC).last_update_id == 201
            assert transport.ws_sessions == 2
            assert transport.rest_calls == 2
        finally:
            stop.set()
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 4. F15: Condition-level retry budget preserved across changing evidence_hash
# ---------------------------------------------------------------------------


def test_f15_condition_level_retry_budget_quarantines_across_changing_evidence_hash(
    tmp_path: Path,
) -> None:
    corpus = SQLiteDirectionalCorpusRepository(tmp_path / "corpus.sqlite3")
    paper = SQLitePaperRepository(tmp_path / "paper.sqlite3")
    corpus.initialize()
    paper.initialize()

    cond_id = "cond-f15-rotating-hash"
    corpus.save_checkpoint_observation(
        checkpoint_id="cp-f15-rot-1",
        asset=Asset.BTC,
        horizon=Horizon.FIVE_MINUTES,
        condition_id=cond_id,
        checkpoint_target_tte_seconds=60,
        feature_schema_version=DIRECTIONAL_FEATURE_SCHEMA_V2,
        observed_at=T0 - timedelta(minutes=6),
        actual_tte_seconds=60,
        payload={
            "market_id": "mkt-f15-rot",
            "window_start": (T0 - timedelta(minutes=10)).isoformat(),
            "window_end": (T0 - timedelta(minutes=5)).isoformat(),
            "real_order_submission": False,
        },
    )

    class _RotatingHashBlockedResolver:
        def __init__(self) -> None:
            self.calls = 0

        async def resolve(
            self,
            *,
            condition_id: str,
            asset: Asset,
            horizon: Horizon,
            expected_market_id: str | None = None,
        ) -> OfficialSettlementResult:
            self.calls += 1
            return OfficialSettlementResult(
                status=OfficialSettlementStatus.SETTLEMENT_BLOCKED,
                market_id=expected_market_id or "mkt-f15-rot",
                condition_id=condition_id,
                asset=asset,
                horizon=horizon,
                winning_side=None,
                settlement_source_kind="OFFICIAL",
                source="GAMMA_CLOB_RECONCILED",
                resolved_at=None,
                observed_at=clock.utc_now(),
                evidence_hash=f"rotating-evidence-hash-{self.calls}",
                reason=f"CLOB_TRANSIENT_FAILURE_{self.calls}",
                evidence={"attempt": self.calls},
            )

    clock = _ManualClock(T0)
    resolver = _RotatingHashBlockedResolver()
    labeler = DirectionalCheckpointLabeler(
        corpus_repository=corpus,
        paper_repository=paper,
        resolver=resolver,  # type: ignore[arg-type]
        clock=clock,
        max_conditions_per_pass=10,
    )

    async def _run() -> None:
        import sqlite3

        for expected_attempt in range(1, 7):
            summary = await labeler.run_once()
            assert summary["corpus_label_conditions_attempted"] == 1
            assert "TypeError" not in str(summary.get("last_label_error") or "")
            totals = paper.corpus_label_attempt_totals_by_condition()
            assert totals[cond_id] == expected_attempt
            latest = paper.latest_corpus_label_tasks_by_condition()[cond_id]
            assert latest.evidence_hash == f"rotating-evidence-hash-{expected_attempt}"
            assert (
                latest.last_reason
                == f"CORPUS_LABEL_BLOCKED:CLOB_TRANSIENT_FAILURE_{expected_attempt}"
            )
            assert "TypeError" not in latest.last_reason
            assert latest.attempt_count == 1
            if expected_attempt < 6:
                assert latest.state == "BLOCKED_RETRYABLE"
                assert summary["corpus_label_conditions_quarantined"] == 0
                assert latest.next_attempt_at is not None
                clock.advance((latest.next_attempt_at - clock.utc_now()) + timedelta(seconds=1))
            else:
                assert latest.state == "QUARANTINED"
                assert latest.next_attempt_at is None
                assert summary["corpus_label_conditions_quarantined"] == 1

        # Verify directly in SQLite that 6 distinct rotating evidence hashes were persisted
        with sqlite3.connect(tmp_path / "paper.sqlite3") as conn:
            rows = conn.execute(
                "SELECT evidence_hash, attempt_count, state, last_reason "
                "FROM paper_corpus_label_tasks WHERE condition_id=? "
                "ORDER BY last_attempt_at ASC",
                (cond_id,),
            ).fetchall()
        assert len(rows) == 6
        assert [row[0] for row in rows] == [f"rotating-evidence-hash-{i}" for i in range(1, 7)]
        assert sum(int(row[1]) for row in rows) == 6
        assert all("TypeError" not in str(row[3]) for row in rows)
        assert rows[-1][2] == "QUARANTINED"

        # Pass 7: quarantined condition MUST NOT be retried even far in the future
        clock.advance(timedelta(days=1))
        after = await labeler.run_once()
        assert after["corpus_label_conditions_attempted"] == 0
        assert resolver.calls == 6

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 5. F03: Burn-in actual window_end - decision_at, unique conditions, run scope
# ---------------------------------------------------------------------------


def _seed_f03_burn_in(
    tmp_path: Path,
    *,
    trades: list[dict[str, object]],
) -> tuple[Path, Path, Path]:
    from direction_engine_v3.models import (
        FIVE_MIN_ARTIFACT_SCHEMA_VERSION,
        compute_v2_artifact_checksum,
    )

    data_dir = tmp_path / "data"
    art_dir = tmp_path / "artifacts"
    data_dir.mkdir()
    art_dir.mkdir()
    corpus = SQLiteDirectionalCorpusRepository(data_dir / "directional_corpus.sqlite3")
    paper = SQLitePaperRepository(data_dir / "paper.sqlite3")
    corpus.initialize()
    paper.initialize()

    trained_through = T0 - timedelta(days=2)
    for idx in range(10):
        ts = trained_through - timedelta(minutes=5 * (idx + 1))
        corpus.save_checkpoint_observation(
            checkpoint_id=f"cp-f03-{idx}",
            asset=Asset.BTC,
            horizon=Horizon.FIVE_MINUTES,
            condition_id=f"corpus-f03-{idx}",
            checkpoint_target_tte_seconds=60,
            feature_schema_version=DIRECTIONAL_FEATURE_SCHEMA_V2,
            observed_at=ts,
            actual_tte_seconds=60,
            payload={
                "market_id": f"mkt-f03-{idx}",
                "window_start": (ts - timedelta(minutes=4)).isoformat(),
                "window_end": (ts + timedelta(minutes=1)).isoformat(),
                "valuation_pricing": {
                    "up_all_in_cost": 0.45,
                    "down_all_in_cost": 0.56,
                    "up_fill_fraction": 1.0,
                    "down_fill_fraction": 1.0,
                },
            },
        )
        corpus.attach_verified_outcome_to_condition_once(
            condition_id=f"corpus-f03-{idx}",
            outcome={"settlement_source_kind": "OFFICIAL", "outcome_up": (idx % 2 == 0)},
            official_resolved_at=ts + timedelta(minutes=2),
            attached_at=ts + timedelta(minutes=3),
        )

    art_body: dict[str, object] = {
        "artifact_schema_version": FIVE_MIN_ARTIFACT_SCHEMA_VERSION,
        "model_id": "FIVE_MIN_BTC_60S_L2_LOGISTIC",
        "asset": "BTC",
        "horizon": "5m",
        "feature_schema_version": DIRECTIONAL_FEATURE_SCHEMA_V2,
        "selected_checkpoint": 60,
        "checkpoint_tolerance_seconds": 12.0,
        "selected_regularization": "strong",
        "l2_penalty": 0.3,
        "dataset": {
            "asset": "BTC",
            "horizon": "5m",
            "unique_conditions": 180,
            "latest": trained_through.isoformat(),
            "checkpoint_counts": {"60": 180},
        },
        "model": {
            "family": "L2_LOGISTIC",
            "feature_names": ["ptb_normalized_distance"],
            "coefficients": [0.5],
            "intercept": 0.0,
            "phi_weight": None,
            "scaler": {"means": [0.0], "scales": [0.01]},
            "platt_calibrator": None,
        },
        "decision_policy": {
            "min_net_edge": 0.03,
            "uncertainty_buffer": 0.01,
            "selection_rule": "argmax_two_sided_net_edge_with_abstain",
        },
        "benchmarks": {
            "L2_LOGISTIC": {
                "brier": 0.17,
                "brier_skill_vs_clob": 0.12,
                "logloss_delta_vs_clob": -0.05,
                "matched_clob_count": 40,
                "clob_coverage": 0.90,
            },
            "CLOB_IMPLIED_PROB": {"brier": 0.20},
        },
        "go_no_go": {
            "verdict": "GO",
            "marker": "FIVE_MIN_BTC_GO",
            "failed_gates": [],
            "gate_table": [],
        },
        "artifact_status": "RESEARCH_ONLY",
        "execution_permission": "NONE",
        "real_order_submission": False,
    }
    checksum = compute_v2_artifact_checksum(art_body)
    art_body["artifact_checksum"] = checksum
    art_path = art_dir / "btc_5m_v2_artifact.json"
    art_path.write_text(json.dumps(art_body, indent=2), encoding="utf-8")

    promo_path = art_dir / "promotions.json"
    save_promotion_record(
        promo_path,
        ModelPromotionRecord(
            promotion_id="promo-btc-r3",
            asset=Asset.BTC,
            horizon=Horizon.FIVE_MINUTES,
            model_id="FIVE_MIN_BTC_60S_L2_LOGISTIC",
            artifact_checksum=checksum,
            artifact_path=str(art_path),
            state=ModelGovernanceState.LIMITED_PAPER,
            execution_permission=ModelExecutionPermission.LIMITED_PAPER,
            promoted_at=trained_through + timedelta(hours=1),
            promoted_by="quant-op",
            go_verdict="GO",
            reason="GO_VERIFIED",
        ),
    )

    for idx, spec in enumerate(trades):
        dec_at = spec.get("decision_at")
        assert isinstance(dec_at, datetime)
        settle_at = dec_at + timedelta(minutes=2)
        payload: dict[str, object] = {
            "model_version": "FIVE_MIN_BTC_60S_L2_LOGISTIC",
            "model_artifact_checksum": checksum,
            "promotion_id": "promo-btc-r3",
            "selected_checkpoint": 60,
            "checkpoint_tolerance_seconds": 12.0,
            "decision_policy": {
                "min_net_edge": "0.03",
                "uncertainty_buffer": "0.01",
                "target_checkpoint_seconds": "60",
                "checkpoint_tolerance_seconds": "12.0",
            },
            "decision_at": dec_at.isoformat(),
            "p_up": "0.80",
            "stake": "1.00",
            "cost_basis_usdc": "1.00",
            "realized_paper_pnl": "0.90",
            "win_loss": "WIN",
            "real_order_submission": False,
        }
        if "window_end" in spec:
            w_end = spec["window_end"]
            if w_end is not None:
                assert isinstance(w_end, datetime)
                payload["window_end"] = w_end.isoformat()
        else:
            payload["window_end"] = (dec_at + timedelta(seconds=60)).isoformat()
        if "paper_run_id" in spec:
            payload["paper_run_id"] = spec["paper_run_id"]

        cid = str(spec.get("condition_id", f"cond-r3-{idx}"))
        paper.save_trade_snapshot(
            trade_id=f"tr-r3-{idx}",
            decision_id=f"dec-r3-{idx}",
            strategy="DIRECTIONAL_EDGE",
            asset="BTC",
            horizon="5m",
            condition_id=cid,
            side="UP",
            status="SETTLED",
            observed_at=dec_at,
            payload=payload,
        )
        paper.save_settlement_once(
            settlement_id=f"set-r3-{idx}",
            trade_id=f"tr-r3-{idx}",
            condition_id=cid,
            official_winning_side="UP",
            selected_side="UP",
            settlement_source_kind="OFFICIAL",
            settlement_source="chainlink-btc-usd",
            official_resolved_at=settle_at,
            official_resolution_observed_at=settle_at,
            settled_at=settle_at,
            filled_shares=Decimal("2"),
            cost_basis_usdc=Decimal("1.00"),
            payout_usdc=Decimal("1.90"),
            realized_paper_pnl=Decimal("0.90"),
            win_loss="WIN",
            evidence_hash=f"ev-r3-{idx}",
            payload={},
        )

    return data_dir, art_dir, promo_path


def test_f03_burn_in_validates_actual_window_end_minus_decision_at_timing(tmp_path: Path) -> None:
    base = T0 - timedelta(hours=6)
    data_dir, art_dir, promo_path = _seed_f03_burn_in(
        tmp_path,
        trades=[
            # Missing window_end despite valid echoed checkpoint policy -> excluded fail-closed
            {"decision_at": base, "window_end": None, "condition_id": "c-missing"},
            # Actual TTE = 180s (outside 60s +/- 12s) despite echoed policy=60s -> excluded!
            {
                "decision_at": base + timedelta(minutes=5),
                "window_end": base + timedelta(minutes=5, seconds=180),
                "condition_id": "c-bad-tte",
            },
            # Actual TTE = 55s (within 60s +/- 12s) -> accepted!
            {
                "decision_at": base + timedelta(minutes=10),
                "window_end": base + timedelta(minutes=10, seconds=55),
                "condition_id": "c-good-tte",
                "paper_run_id": "run-single",
            },
        ],
    )
    report = run_5m_burn_in_audit(
        data_dir=data_dir,
        artifact_dir=art_dir,
        promotion_store_path=promo_path,
        policy=FiveMinBurnInPolicy(minimum_labeled_conditions=5, minimum_burn_in_trades=2),
        now=T0,
    )
    btc = report.assets["BTC"]
    assert btc.settled_trade_count == 1
    assert btc.settled_unique_condition_count == 1
    assert btc.excluded_trade_count == 2
    assert btc.excluded_trade_reasons == {
        "CHECKPOINT_TIMING_OUT_OF_WINDOW": 1,
        "MISSING_WINDOW_END": 1,
    }
    assert btc.evaluated_paper_run_ids == ("run-single",)
    assert btc.mixed_paper_runs is False


def test_f03_burn_in_separates_unique_conditions_from_trades_and_reports_run_scope(
    tmp_path: Path,
) -> None:
    base = T0 - timedelta(hours=6)
    # 20 winning trades concentrated on ONLY 4 unique conditions across 2 paper_run_ids
    trades = [
        {
            "decision_at": base + timedelta(minutes=5 * idx),
            "condition_id": f"repeated-cond-{idx % 4}",
            "paper_run_id": "run-alpha" if idx < 10 else "run-beta",
        }
        for idx in range(20)
    ]
    data_dir, art_dir, promo_path = _seed_f03_burn_in(tmp_path, trades=trades)
    report = run_5m_burn_in_audit(
        data_dir=data_dir,
        artifact_dir=art_dir,
        promotion_store_path=promo_path,
        policy=FiveMinBurnInPolicy(minimum_labeled_conditions=5, minimum_burn_in_trades=20),
        now=T0,
    )
    btc = report.assets["BTC"]
    assert btc.settled_trade_count == 20
    assert btc.settled_unique_condition_count == 4
    assert btc.verdict == "INSUFFICIENT_EVIDENCE"
    assert "BURN_IN_UNIQUE_CONDITIONS_INSUFFICIENT" in btc.failed_gates
    assert btc.evaluated_paper_run_ids == ("run-alpha", "run-beta")
    assert btc.mixed_paper_runs is True
    assert report.evaluated_paper_run_ids == ("run-alpha", "run-beta")
    assert report.mixed_paper_runs is True

    md = render_5m_burn_in_markdown(report)
    assert "Evaluated Paper Run Scope" in md
    assert "run-alpha" in md and "run-beta" in md
    assert "Independent Settled Conditions: `4`" in md
    assert "mixed_runs=`True`" in md


# ---------------------------------------------------------------------------
# 6A. Follow-up: Kelly re-pricing budget consistency
# ---------------------------------------------------------------------------


def test_followup_kelly_reprice_budget_converges_and_never_exceeds_max_budget(
    tmp_path: Path,
) -> None:
    clock = _SteppingClock([OBS_TIME, OBS_TIME, OBS_TIME])
    daemon, paper, disc = _make_daemon(tmp_path, clock=clock)
    # 5 cheap shares at 0.25 (initial 5-share probe passes with strong edge), then deeper
    # shares at 0.31 so Kelly sizing (>5 shares) walks deeper, pushes all-in cost above
    # max_budget_usdc, and triggers the post-reprice convergence loop.
    steep_book = _book(
        "down-tok",
        bids=(("0.22", "20"),),
        asks=(("0.25", "5"), ("0.31", "50")),
        book_ts=OBS_TIME - timedelta(seconds=1),
    )
    _, traded = daemon._evaluate_directional(
        _state(disc, down_book=steep_book),
        cycle_id="cycle-kelly-reprice",
    )
    assert traded is True
    trades = paper.trades()
    assert len(trades) == 1
    payload = trades[0].payload
    final_cost = Decimal(str(payload["final_required_capital_usdc"]))
    max_budget = Decimal(str(payload["max_budget_usdc"]))
    kelly_target_stake = Decimal(str(payload["kelly_target_stake_usdc"]))
    assert int(str(payload["budget_reprice_steps"])) >= 1
    assert final_cost <= kelly_target_stake <= max_budget
    assert Decimal(str(payload["cost_basis_usdc"])) <= kelly_target_stake <= max_budget


# ---------------------------------------------------------------------------
# 6B. Follow-up: Legacy orphan execution rejects conflicting retry fail-closed
# ---------------------------------------------------------------------------


def _make_plan(
    *,
    plan_id: str,
    idempotency_key: str,
    decision_id: str,
    token_id: str = "tok-up-1",
    quantity: Decimal = Decimal("5"),
    limit_price: Decimal = Decimal("0.40"),
) -> ExecutionPlan:
    return ExecutionPlan(
        plan_id=plan_id,
        decision_id=decision_id,
        risk_decision_id=f"risk-{plan_id}",
        mode=TradingMode.PAPER,
        intents=(
            OrderIntent(
                client_order_id=f"cid-{plan_id}",
                candidate_id=f"cand-{plan_id}",
                strategy=StrategyKind.DIRECTIONAL_EDGE,
                market_id="mkt-orphan-1",
                token_id=token_id,
                side=OrderSide.BUY,
                quantity=quantity,
                limit_price=limit_price,
                time_in_force=TimeInForce.FOK,
                created_at=T0,
                expires_at=T0 + timedelta(minutes=2),
            ),
        ),
        idempotency_key=idempotency_key,
        created_at=T0,
        expires_at=T0 + timedelta(minutes=2),
    )


def _make_evidence(plan: ExecutionPlan) -> tuple[PaperFillEvidence, ...]:
    intent = plan.intents[0]
    return (
        PaperFillEvidence(
            client_order_id=intent.client_order_id,
            filled_quantity=intent.quantity,
            average_price=intent.limit_price,
            fee=Decimal("0.01"),
            source_ts=T0,
            recv_ts=T0,
        ),
    )


def test_followup_legacy_orphan_execution_rejects_conflicting_retry_fail_closed(
    tmp_path: Path,
) -> None:
    repo = SQLitePaperRepository(tmp_path / "paper.sqlite3")
    repo.initialize()
    gateway = PaperGateway(repo)

    orig_plan = _make_plan(
        plan_id="plan-orig",
        idempotency_key="idem-orphan-1",
        decision_id="dec-orig",
        quantity=Decimal("5"),
        limit_price=Decimal("0.40"),
    )
    # Seed a legacy orphan row in paper_executions WITHOUT any paper_trade_snapshots row
    gateway.execute(
        orig_plan,
        _make_evidence(orig_plan),
        now=T0,
        kill_switch_active=False,
        ledger_reconciled=True,
    )
    assert repo.get("idem-orphan-1") is not None
    assert repo.trade_by_id("idem-orphan-1") is None

    # Conflict 1: same idempotency_key, different plan_id -> MUST raise ValueError fail-closed
    conflict_plan_id = _make_plan(
        plan_id="plan-CONFLICT",
        idempotency_key="idem-orphan-1",
        decision_id="dec-orig",
    )
    with pytest.raises(ValueError, match="conflicting retry"):
        gateway.execute_with_trade_snapshot(
            conflict_plan_id,
            _make_evidence(conflict_plan_id),
            now=T0,
            kill_switch_active=False,
            ledger_reconciled=True,
            strategy="DIRECTIONAL_EDGE",
            asset="BTC",
            horizon="5m",
            condition_id="cond-orphan-1",
            side="UP",
            trade_payload={"real_order_submission": False},
            observed_at=T0,
        )
    assert repo.trade_by_id("idem-orphan-1") is None

    # Conflict 2: same idempotency_key and plan_id, different quantity -> MUST raise ValueError
    conflict_qty_plan = _make_plan(
        plan_id="plan-orig",
        idempotency_key="idem-orphan-1",
        decision_id="dec-orig",
        quantity=Decimal("10"),
        limit_price=Decimal("0.40"),
    )
    with pytest.raises(ValueError, match="conflicting retry"):
        gateway.execute_with_trade_snapshot(
            conflict_qty_plan,
            _make_evidence(conflict_qty_plan),
            now=T0,
            kill_switch_active=False,
            ledger_reconciled=True,
            strategy="DIRECTIONAL_EDGE",
            asset="BTC",
            horizon="5m",
            condition_id="cond-orphan-1",
            side="UP",
            trade_payload={"real_order_submission": False},
            observed_at=T0,
        )
    assert repo.trade_by_id("idem-orphan-1") is None

    # Conflict 3: direct repository call with conflicting plan_id -> MUST raise ValueError
    with pytest.raises(ValueError, match="conflicting retry"):
        repo.save_execution_and_trade_snapshot_once(
            idempotency_key="idem-orphan-1",
            plan_id="plan-DIRECT-CONFLICT",
            execution_payload={"plan": {"decision_id": "dec-other"}},
            recorded_at=T0,
            trade_id="idem-orphan-1",
            decision_id="dec-other",
            strategy="DIRECTIONAL_EDGE",
            asset="BTC",
            horizon="5m",
            condition_id="cond-other",
            side="DOWN",
            status="OPEN",
            trade_payload={"real_order_submission": False},
            observed_at=T0,
        )
    assert repo.trade_by_id("idem-orphan-1") is None

    # Conflict 4: SAME plan and SAME fill evidence, conflicting trade_payload shares -> FAIL CLOSED
    orig_evidence = _make_evidence(orig_plan)
    for bad_label, bad_payload in (
        ("shares", {"shares": "10", "stake": "2.01", "cost_basis_usdc": "2.01"}),
        ("filled_shares", {"filled_shares": "3", "stake": "2.01", "cost_basis_usdc": "2.01"}),
        ("stake", {"shares": "5", "stake": "9.99", "cost_basis_usdc": "9.99"}),
        ("cost_basis_usdc", {"shares": "5", "cost_basis_usdc": "1.00"}),
        ("cost_basis", {"shares": "5", "cost_basis": "5.50"}),
        ("stake_vs_cost_basis", {"shares": "5", "stake": "2.01", "cost_basis_usdc": "2.50"}),
        ("fee", {"shares": "5", "stake": "2.01", "cost_basis_usdc": "2.01", "fee": "0.50"}),
    ):
        with pytest.raises(ValueError, match="conflicting trade payload"):
            gateway.execute_with_trade_snapshot(
                orig_plan,
                orig_evidence,
                now=T0,
                kill_switch_active=False,
                ledger_reconciled=True,
                strategy="DIRECTIONAL_EDGE",
                asset="BTC",
                horizon="5m",
                condition_id="cond-orphan-1",
                side="UP",
                trade_payload={**bad_payload, "real_order_submission": False},
                observed_at=T0,
            )
        assert repo.trade_by_id("idem-orphan-1") is None, f"orphan repaired on bad {bad_label}"

    # Conflict 5: SAME plan, conflicting fill evidence -> FAIL CLOSED
    bad_evidence = (
        PaperFillEvidence(
            client_order_id=orig_plan.intents[0].client_order_id,
            filled_quantity=Decimal("5"),
            average_price=Decimal("0.60"),
            fee=Decimal("0.01"),
            source_ts=T0,
            recv_ts=T0,
        ),
    )
    with pytest.raises(ValueError, match="conflicting retry fill evidence"):
        gateway.execute_with_trade_snapshot(
            orig_plan,
            bad_evidence,
            now=T0,
            kill_switch_active=False,
            ledger_reconciled=True,
            strategy="DIRECTIONAL_EDGE",
            asset="BTC",
            horizon="5m",
            condition_id="cond-orphan-1",
            side="UP",
            trade_payload={
                "shares": "5",
                "stake": "2.01",
                "cost_basis_usdc": "2.01",
                "real_order_submission": False,
            },
            observed_at=T0,
        )
    assert repo.trade_by_id("idem-orphan-1") is None

    # Conflict 6: direct repository call with SAME plan_id/plan but conflicting shares/cost_basis
    stored_orphan = repo.get("idem-orphan-1")
    assert stored_orphan is not None
    with pytest.raises(ValueError, match="conflicting trade payload"):
        repo.save_execution_and_trade_snapshot_once(
            idempotency_key="idem-orphan-1",
            plan_id="plan-orig",
            execution_payload=stored_orphan.payload,
            recorded_at=T0,
            trade_id="idem-orphan-1",
            decision_id="dec-orig",
            strategy="DIRECTIONAL_EDGE",
            asset="BTC",
            horizon="5m",
            condition_id="cond-orphan-1",
            side="UP",
            status="OPEN",
            trade_payload={
                "shares": "12",
                "stake": "8.00",
                "cost_basis_usdc": "8.00",
                "real_order_submission": False,
            },
            observed_at=T0,
        )
    assert repo.trade_by_id("idem-orphan-1") is None

    # Exact matching retry against legacy orphan -> allowed and cleanly repairs trade snapshot
    repaired_res, repaired_trade = gateway.execute_with_trade_snapshot(
        orig_plan,
        orig_evidence,
        now=T0,
        kill_switch_active=False,
        ledger_reconciled=True,
        strategy="DIRECTIONAL_EDGE",
        asset="BTC",
        horizon="5m",
        condition_id="cond-orphan-1",
        side="UP",
        trade_payload={
            "shares": "5",
            "stake": "2.01",
            "cost_basis_usdc": "2.01",
            "fee": "0.01",
            "real_order_submission": False,
        },
        observed_at=T0,
    )
    assert repaired_res.duplicate is True
    assert repaired_res.plan_id == "plan-orig"
    assert repaired_trade.trade_id == "idem-orphan-1"
    assert repaired_trade.payload["shares"] == "5"
    assert repaired_trade.payload["cost_basis_usdc"] == "2.01"
    assert repo.trade_by_id("idem-orphan-1") is not None

    # Duplicate retry AFTER repair with conflicting cost_basis_usdc -> STILL fails closed!
    with pytest.raises(ValueError, match="conflicting trade payload"):
        gateway.execute_with_trade_snapshot(
            orig_plan,
            orig_evidence,
            now=T0,
            kill_switch_active=False,
            ledger_reconciled=True,
            strategy="DIRECTIONAL_EDGE",
            asset="BTC",
            horizon="5m",
            condition_id="cond-orphan-1",
            side="UP",
            trade_payload={
                "shares": "5",
                "stake": "7.77",
                "cost_basis_usdc": "7.77",
                "real_order_submission": False,
            },
            observed_at=T0,
        )


def test_extra2_legacy_orphan_missing_cost_and_alias_normalize_open_cost_basis(
    tmp_path: Path,
) -> None:
    """Canonical 5 @ 0.25 (fee 0 -> 1.25 USDC) orphan repair never produces 0-cost OPEN rows."""

    def _seed_orphan(
        db_name: str, idem: str
    ) -> tuple[
        SQLitePaperRepository, PaperGateway, ExecutionPlan, tuple[PaperFillEvidence, ...]
    ]:
        repo = SQLitePaperRepository(tmp_path / db_name)
        repo.initialize()
        gw = PaperGateway(repo)
        p = _make_plan(
            plan_id=f"plan-{idem}",
            idempotency_key=idem,
            decision_id=f"dec-{idem}",
            quantity=Decimal("5"),
            limit_price=Decimal("0.25"),
        )
        ev = (
            PaperFillEvidence(
                client_order_id=p.intents[0].client_order_id,
                filled_quantity=Decimal("5"),
                average_price=Decimal("0.25"),
                fee=Decimal("0"),
                source_ts=T0,
                recv_ts=T0,
            ),
        )
        gw.execute(p, ev, now=T0, kill_switch_active=False, ledger_reconciled=True)
        assert repo.get(idem) is not None
        assert repo.trade_by_id(idem) is None
        return repo, gw, p, ev

    # Case 1: {"shares": "5"} (missing cost) -> derives canonical 1.25 USDC cost_basis_usdc!
    repo1, gw1, p1, ev1 = _seed_orphan("missing_cost.sqlite3", "idem-miss-cost")
    _, trade1 = gw1.execute_with_trade_snapshot(
        p1,
        ev1,
        now=T0,
        kill_switch_active=False,
        ledger_reconciled=True,
        strategy="DIRECTIONAL_EDGE",
        asset="BTC",
        horizon="5m",
        condition_id="cond-miss-cost",
        side="UP",
        trade_payload={"shares": "5"},
        observed_at=T0,
    )
    assert trade1.status == "OPEN"
    assert trade1.payload["cost_basis_usdc"] == "1.25"
    assert trade1.payload["stake"] == "1.25"
    summary1 = repo1.summary(now=T0)
    assert summary1["open_cost_basis"] == "1.25"
    assert summary1["spendable_capital"] == "38.75"

    # Case 2: {"shares": "5", "cost_basis": "1.25"} -> normalizes cost_basis -> cost_basis_usdc!
    repo2, gw2, p2, ev2 = _seed_orphan("alias_cost.sqlite3", "idem-alias-cost")
    _, trade2 = gw2.execute_with_trade_snapshot(
        p2,
        ev2,
        now=T0,
        kill_switch_active=False,
        ledger_reconciled=True,
        strategy="DIRECTIONAL_EDGE",
        asset="BTC",
        horizon="5m",
        condition_id="cond-alias-cost",
        side="UP",
        trade_payload={"shares": "5", "cost_basis": "1.25"},
        observed_at=T0,
    )
    assert trade2.status == "OPEN"
    assert trade2.payload["cost_basis_usdc"] == "1.25"
    summary2 = repo2.summary(now=T0)
    assert summary2["open_cost_basis"] == "1.25"
    assert summary2["spendable_capital"] == "38.75"

    # Case 3: Explicit None on cost/share keys -> FAIL CLOSED, 0 rows written to snapshots!
    repo3, gw3, p3, ev3 = _seed_orphan("none_cost.sqlite3", "idem-none-cost")
    for bad_none_payload in (
        {"shares": "5", "cost_basis_usdc": None},
        {"shares": "5", "stake": None},
        {"shares": "5", "cost_basis": None},
        {"shares": None, "cost_basis_usdc": "1.25"},
    ):
        with pytest.raises(ValueError, match="None is not allowed"):
            gw3.execute_with_trade_snapshot(
                p3,
                ev3,
                now=T0,
                kill_switch_active=False,
                ledger_reconciled=True,
                strategy="DIRECTIONAL_EDGE",
                asset="BTC",
                horizon="5m",
                condition_id="cond-none-cost",
                side="UP",
                trade_payload=bad_none_payload,
                observed_at=T0,
            )
        assert repo3.trade_by_id("idem-none-cost") is None
    assert repo3.summary(now=T0)["open_cost_basis"] == "0"

    # Case 4: Direct repo OPEN save with no canonical fills and no cost -> FAIL CLOSED!
    repo4 = SQLitePaperRepository(tmp_path / "no_fills_open.sqlite3")
    repo4.initialize()
    with pytest.raises(ValueError, match="OPEN trade snapshot"):
        repo4.save_execution_and_trade_snapshot_once(
            idempotency_key="idem-no-fills",
            plan_id="plan-no-fills",
            execution_payload={"plan": {"decision_id": "dec-nf"}, "result": {"fills": []}},
            recorded_at=T0,
            trade_id="idem-no-fills",
            decision_id="dec-nf",
            strategy="DIRECTIONAL_EDGE",
            asset="BTC",
            horizon="5m",
            condition_id="cond-nf",
            side="UP",
            status="OPEN",
            trade_payload={"shares": "0"},
            observed_at=T0,
        )
    assert repo4.trade_by_id("idem-no-fills") is None
