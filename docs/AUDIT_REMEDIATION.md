# Stage 1–5 Technical Audit Remediation Record

## 1. Scope, Provenance & Safety Posture

- **Repository:** `23emrahgunes/direction-engineV3`
- **Audited Base Branch / Commit:** `feat/stage1-5m-data-features` @ `b8f5239aff7ffbdab7c2a7f309198a217c2c02c2` (PR #1)
- **Remediation Branch:** `fix/stage1-5-audit-remediation`
- **Market Scope:** `BTC`, `ETH`, `SOL`, `XRP` across `5m`, `15m`, `1h` (unchanged)
- **Safety Posture:** `APP_MODE=PAPER`, `LIVE_TRADING_ENABLED=False`, `LIVE_AUTO_ARM=False`, `real_order_submission=False`. No LIVE path, signing path, or real-order submission was enabled. No existing data was deleted or reset. No VPS deployment or merge to `main` was performed.
- **Verification Boundary (CRITICAL DISTINCTION):**
  - **Software remediation verified:** All 19 independently confirmed software defects (`F01`–`F17`, `EXTRA-1`, `EXTRA-2`) have been remediated in code and verified by automated unit/integration/regression tests (see exact counts in Section 5).
  - **Live market performance NOT verified:** Passing software, replay, and paper-simulation tests proves deterministic code correctness only. It does **NOT** prove live market predictive edge, real-world execution fill quality, or live profitability.
  - **External network/credential verification status:** Live authenticated WebSocket connectivity to Polymarket PolyBolt (`wss://ws-live-v2.polymarket.com/ws`, `F17`) is explicitly **`BLOCKED`** in this sandbox due to the absence of live CLOB L2 API credentials and outbound authenticated exchange access.

---

## 2. Executive Finding Matrix (All 19 Items)

| ID | Category | Verdict | Start Commit | Fix Commit | Status | Remaining Risk / External Blocker |
|---|---|---|---|---|---|---|
| `F01` | Data Accuracy | `CONFIRMED` | `b8f5239` | `93c4fa5` | `VERIFIED` | Live Binance WS reconnect soak not run in offline sandbox; local book snapshot/delta/resync logic verified by unit tests. |
| `F02` | Fees / Cost | `CONFIRMED` | `b8f5239` | `239742c` | `VERIFIED` | Polymarket fee schedule is effective-date & endpoint dependent; live `/fee-rate` schema drift remains fail-closed. |
| `F03` | Burn-In Attribution | `CONFIRMED` | `b8f5239` | `2ad77ce` | `VERIFIED` | Pre-remediation legacy paper snapshots lack artifact checksum / promotion metadata and are explicitly excluded from positive evidence (never deleted). |
| `F04` | Fail-Closed Verdict | `CONFIRMED` | `b8f5239` | `2ad77ce` | `VERIFIED` | Burn-in report remains read-only; live burn-in evidence must still accumulate before any `GO_PAPER_CANDIDATE` decision. |
| `F05` | Entry Clock | `CONFIRMED` | `b8f5239` | `a06d527` | `VERIFIED` | Verified through real `ShadowDaemon._evaluate_directional` execution path with advancing clock; live VPS clock skew still requires NTP monitoring. |
| `F06` | Sizing / Min Order | `CONFIRMED` | `b8f5239` | `a06d527` | `VERIFIED` | Uses book `minimum_order_size` and `0.01` share step; exchange-side tick/lot rule changes must continue to be validated from CLOB metadata. |
| `F07` | Daily Loss Limit | `CONFIRMED` | `b8f5239` | `a06d527` | `VERIFIED` | Daily PnL is bounded to UTC calendar day by `settled_at`; unsettled mark-to-market loss is bounded separately by open exposure/capital caps. |
| `F08` | Checkpoint Policy | `CONFIRMED` | `b8f5239` | `2ad77ce` | `VERIFIED` | Runtime enforces artifact `selected_checkpoint ± checkpoint_tolerance_seconds`; multi-checkpoint execution requires separate training & validation. |
| `F09` | Future History | `CONFIRMED` | `b8f5239` | `93c4fa5` | `VERIFIED` | Strict `source_ts <= observed_at` and `recv_ts <= observed_at` across references, books, L5, perp, and trades. |
| `F10` | Bootstrap CI | `CONFIRMED` | `b8f5239` | `585a077` | `VERIFIED` | Circular moving block bootstrap addresses serial dependence and power-of-2 sample collapse; small-sample statistical power remains inherently limited. |
| `F11` | Matched CLOB | `CONFIRMED` | `b8f5239` | `585a077` | `VERIFIED` | Model vs CLOB skill is computed strictly on exact paired `(condition_id, target, observed_at)` rows; overall vs matched metrics reported separately. |
| `F12` | Holdout Minimum | `CONFIRMED` | `b8f5239` | `585a077` | `VERIFIED` | Enforced post-filter with both classes and fold-internal feature selection; real 5m corpus accumulation still required for out-of-sample model validation. |
| `F13` | Official PTB / Time | `CONFIRMED` | `b8f5239` | `93c4fa5` | `VERIFIED` | Separates `source_ts`, `publisher_ts`, `recv_ts`; rejects stale payload masked by fresh publisher timestamp; 5m PTB tolerance capped at `<= 15s`. |
| `F14` | Feature Warm-up | `CONFIRMED` | `b8f5239` | `93c4fa5` | `VERIFIED` | Enforces required history span (`minimum_span=60s` in daemon; no `references[0]` fallback in windowed returns; `>= 10s` span in realized volatility). |
| `F15` | Label Queue Fairness | `CONFIRMED` | `b8f5239` | `93c4fa5` | `VERIFIED` | Exponential backoff, attempt-fair ordering, terminal states (`TERMINAL_VOID`, `TERMINAL_INVALID`), and `QUARANTINED` cap prevent head-of-line blocking. |
| `F16` | `TRAINING_READY` Gate | `CONFIRMED` | `b8f5239` | `93c4fa5` | `VERIFIED` | Requires complete required signal feature set (v1/v2), finite values, and non-future timestamps before any record counts as `TRAINING_READY`. |
| `F17` | RTDS / PolyBolt | `CONFIRMED` | `b8f5239` | `239742c` | `BLOCKED` (live WS) / `VERIFIED` (unit) | Protocol adapter, L2 auth redaction, exact Decimal parsing, sequence tracking, reconnect decisions, and collector fail-closed integration are unit-verified; **live authenticated connection to `wss://ws-live-v2.polymarket.com/ws` is `BLOCKED`** (no live CLOB credentials / external WS access in VM). |
| `EXTRA-1` | Partial Fill Pricing | `CONFIRMED` | `b8f5239` | `a06d527` | `VERIFIED` | Partial fills (`fill_fraction < 1`) are rejected as non-executable across daemon pricing helpers, `five_minute_trainer`, `five_minute_burn_in`, `sol5m_go_no_go`, and `sol5m_prospective`. |
| `EXTRA-2` | Atomic Persistence | `CONFIRMED` | `b8f5239` | `a06d527` | `VERIFIED` | `PaperGateway.execute_with_trade_snapshot` writes `paper_executions`, `audit_events`, and `paper_trade_snapshots` in one `BEGIN IMMEDIATE` SQLite transaction; rollback verified via trigger fault injection. |

---

## 3. Detailed Finding Records

### Wave 1 — Data Accuracy (`93c4fa5ec0456dbc0ff1894ff217dc3aff366534`)

#### `F01` — Binance Diff-Depth Local Order Book Maintenance
- **Verdict:** `CONFIRMED` | **Status:** `VERIFIED`
- **Start / Fix Commit:** `b8f5239` -> `93c4fa5`
- **Changed Files:** `src/direction_engine_v3/adapters/binance/market_data.py`, `src/direction_engine_v3/adapters/binance/__init__.py`, `src/direction_engine_v3/market_data/binance_runtime.py`, `tests/unit/test_audit_wave1_data_accuracy.py`, `tests/unit/test_stage1_5m_data_pipeline.py`
- **Before Behavior:** `@depth@100ms` delta messages were parsed as if the first bid/ask level in each delta frame represented top-of-book best bid/ask, corrupting mid-price, spread, and L5 imbalance on one-sided updates, level deletions (`qty == 0`), or out-of-sequence frames.
- **After Behavior:** Implemented `BinanceLocalOrderBook` with REST depth snapshot synchronization (`parse_rest_depth_snapshot`), delta parsing (`parse_depth_delta`), strict Binance sequence validation (`U <= lastUpdateId + 1 <= u`, `U == prev_u + 1` / `pu`), `qty == 0` level deletion, one-sided update preservation, automatic resync on sequence gap or crossed book, and L5 snapshot derivation strictly from the resting book.
- **Verification:** `python3 -m pytest -q tests/unit/test_audit_wave1_data_accuracy.py tests/unit/test_stage1_5m_data_pipeline.py` (passed).

#### `F09` — Future History Exclusion in Feature Generation
- **Verdict:** `CONFIRMED` | **Status:** `VERIFIED`
- **Start / Fix Commit:** `b8f5239` -> `93c4fa5`
- **Changed Files:** `src/direction_engine_v3/features/temporal.py`, `src/direction_engine_v3/features/directional.py`, `tests/unit/test_audit_wave1_data_accuracy.py`, `tests/unit/test_v3152_directional_runtime.py`
- **Before Behavior:** Feature builders checked freshness only on the current reference while allowing buffered history items (references, books, L5, perp, trades) with `source_ts > observed_at` or `recv_ts > observed_at` into calculations.
- **After Behavior:** Every temporal buffer (`references`, `books`, `l5_books`, `perp_references`, `trades`) is filtered with strict `source_ts <= observed_at` and `recv_ts <= observed_at`. Feature timestamps reflect only inputs actually used in computation.
- **Verification:** `tests/unit/test_audit_wave1_data_accuracy.py` verifies future references/L5/perp/trades are excluded and cannot leak into features.

#### `F13` — Official Reference & PTB Timestamp Integrity
- **Verdict:** `CONFIRMED` | **Status:** `VERIFIED`
- **Start / Fix Commit:** `b8f5239` -> `93c4fa5`
- **Changed Files:** `src/direction_engine_v3/domain/contracts.py`, `src/direction_engine_v3/market_data/official.py`, `src/direction_engine_v3/market_data/official_runtime.py`, `tests/unit/test_audit_wave1_data_accuracy.py`
- **Before Behavior:** Fresh publisher timestamps could mask stale payload source timestamps, and 5m PTB matching tolerated overly loose time offsets.
- **After Behavior:** Added separate `publisher_ts` on `OfficialReference`; payload `source_ts` is never overwritten by `publisher_ts`; excessive `publisher_ts - source_ts` lag is rejected fail-closed; 5m PTB tolerance is capped to `<= 15s`.
- **Verification:** `tests/unit/test_audit_wave1_data_accuracy.py` verifies stale source timestamps under fresh publisher timestamps are rejected and `<= 15s` 5m PTB tolerance is enforced.

#### `F14` — Feature Warm-up & Minimum History Span
- **Verdict:** `CONFIRMED` | **Status:** `VERIFIED`
- **Start / Fix Commit:** `b8f5239` -> `93c4fa5`
- **Changed Files:** `src/direction_engine_v3/features/temporal.py`, `src/direction_engine_v3/features/directional.py`, `src/direction_engine_v3/shadow/daemon.py`, `tests/unit/test_audit_wave1_data_accuracy.py`
- **Before Behavior:** A `0.2s` history window could report ready for `10s`/`30s`/`60s` returns because `_windowed_log_return` fell back to `references[0]` and realized volatility accepted sub-second spans.
- **After Behavior:** Enforced explicit `minimum_span` (`60s` in daemon runtime), removed the `references[0]` fallback in `_windowed_log_return`, and required `>= 10s` span in `_realized_vol_per_sqrt_sec`. Insufficient history fails closed rather than emitting fabricated returns.
- **Verification:** `tests/unit/test_audit_wave1_data_accuracy.py` confirms `0.2s` history is rejected as not warmed up and returns/volatility require full lookback coverage.

#### `F15` — Official Label Queue Anti-Starvation & Quarantine
- **Verdict:** `CONFIRMED` | **Status:** `VERIFIED`
- **Start / Fix Commit:** `b8f5239` -> `93c4fa5`
- **Changed Files:** `src/direction_engine_v3/settlement/official.py`, `src/direction_engine_v3/storage/directional_corpus.py`, `tests/unit/test_audit_wave1_data_accuracy.py`
- **Before Behavior:** Unresolvable legacy condition IDs stayed at the head of the queue and repeatedly consumed batch slots, starving newer valid conditions.
- **After Behavior:** Added fair attempt-ordered queue selection, `excluded_condition_ids` skipping, exponential retry backoff, terminal state transitions (`TERMINAL_VOID`, `TERMINAL_INVALID`), and `QUARANTINED` promotion after 6 failed attempts or conflicting resolutions.
- **Verification:** `tests/unit/test_audit_wave1_data_accuracy.py` verifies broken old records back off / quarantine and never block newer valid records.

#### `F16` — Strict `TRAINING_READY` Record Validation
- **Verdict:** `CONFIRMED` | **Status:** `VERIFIED`
- **Start / Fix Commit:** `b8f5239` -> `93c4fa5`
- **Changed Files:** `src/direction_engine_v3/storage/directional_corpus.py`, `scripts/check_5m_dataset_health.py`, `tests/integration/test_dashboard_api.py`, `tests/unit/test_audit_wave1_data_accuracy.py`, `tests/unit/test_v3154_directional_paper_runtime.py`
- **Before Behavior:** Records with empty feature vectors or missing required signal features could still qualify as `TRAINING_READY`.
- **After Behavior:** `_record_is_training_ready` enforces presence of the complete `REQUIRED_SIGNAL_FEATURES` (or `REQUIRED_SIGNAL_FEATURES_V2` for v2 schemas), finite numeric values, and non-future feature/source timestamps.
- **Verification:** `tests/unit/test_audit_wave1_data_accuracy.py` and `tests/unit/test_v3154_directional_paper_runtime.py` confirm partial/empty/NaN/future-timestamp records are excluded.

---

### Wave 2 — External Fee & PolyBolt Contracts (`239742c870a5b701615d65eac0b98df4cf37db58`)

#### `F02` — Polymarket Crypto Fee Curve & Provenance Binding
- **Verdict:** `CONFIRMED` | **Status:** `VERIFIED`
- **Start / Fix Commit:** `b8f5239` -> `239742c`
- **Changed Files:** `src/direction_engine_v3/adapters/polymarket/market_data.py`, `src/direction_engine_v3/market_data/contracts.py`, `src/direction_engine_v3/pricing/contracts.py`, `src/direction_engine_v3/pricing/fees.py`, `src/direction_engine_v3/pricing/simulation.py`, `src/direction_engine_v3/shadow/daemon.py`, `tests/unit/test_audit_wave2_fees_polybolt.py`, `tests/unit/test_stage1_5m_data_pipeline.py`
- **Before Behavior:** Used legacy fixed default fee parameters without effective-date regime awareness, did not fail closed on unknown/partial dynamic fee schemas or mismatched UP/DOWN schedules, and did not persist full fee provenance on pricing records.
- **After Behavior:** Implemented Polymarket CLOB V2 crypto curve `0.072 * p * (1 - p)` (`exponent=1`) effective `2026-04-28T11:00:00Z` vs V1 `0.25 * (p * (1 - p))^2` pre-V2 across `5m`/`15m`/`1h` crypto markets; fails closed on partial dynamic schemas, unsupported `fee_type`/`fee_mode`, non-crypto category, `base_fee > 1000`, and `_shared_fee_schedule` mismatch; binds `fee_formula_version`, `fee_schedule_version`, `fee_rate`, `fee_exponent`, `fee_buffer_bps`, and `fee_schedule_recv_ts` onto `FeeQuote`, `DepthSimulation`, and checkpoint `valuation_pricing`.
- **Verification:** `tests/unit/test_audit_wave2_fees_polybolt.py` tests BTC/ETH/SOL/XRP, pre-V2 vs V2 dates, multiple price levels (`0.05`–`0.95`), varying share sizes, and fail-closed rejection on malformed/unknown fee schemas.

#### `F17` — Official Chainlink RTDS / PolyBolt Protocol Adapter
- **Verdict:** `CONFIRMED` | **Status:** `BLOCKED` (live WS connectivity) / `VERIFIED` (unit & collector integration)
- **Start / Fix Commit:** `b8f5239` -> `239742c`
- **Changed Files:** `src/direction_engine_v3/adapters/chainlink/polybolt.py`, `src/direction_engine_v3/adapters/chainlink/__init__.py`, `src/direction_engine_v3/market_data/official_runtime.py`, `src/direction_engine_v3/shadow/daemon.py`, `tests/unit/test_audit_wave2_fees_polybolt.py`
- **Before Behavior:** Official Chainlink TWAP collection lacked PolyBolt (`wss://ws-live-v2.polymarket.com/ws`) L2 auth handshake, 60s `price.crypto.twap` batch subscription, exact `full_accuracy_value` parsing, sequence gap tracking, and close-code reconnect policy.
- **After Behavior:** Added `polybolt.py` (`PolyBoltCredentials` with redacted `__repr__`/`__str__`, L2 auth handshake, 60s-only `price.crypto.twap` batch subscribe for `btcusd`/`ethusd`/`solusd`/`xrpusd`, exact Decimal `full_accuracy_value`, strict `"chainlink"` provider check, `PolyBoltSequenceTracker`, close-code reconnect policy for `4001`/`4008`/`4003`/`4002`/`1006`, isolated `PolyBoltSessionRunner` separate from credential-free `PublicTransport`). Integrated into `ChainlinkTwapCollector`, `OfficialPriceToBeatService.live_stream_ready`, and daemon `live_official_stream_ready` telemetry. Proxy data is never substituted for missing official references.
- **Verification & Blocker:** All unit/collector integration tests in `tests/unit/test_audit_wave2_fees_polybolt.py` pass; **live authenticated connection to `wss://ws-live-v2.polymarket.com/ws` is `BLOCKED`** in this environment (no live CLOB L2 credentials or authenticated outbound exchange access) and is NOT claimed verified by unit tests.

---

### Wave 3 — Trainer & Model Acceptance (`585a077890e65f52d6d31253fd6793eac8dcc294`)

#### `F10` — Seedable Circular Block Bootstrap & Uncertainty Gate
- **Verdict:** `CONFIRMED` | **Status:** `VERIFIED`
- **Start / Fix Commit:** `b8f5239` -> `585a077`
- **Changed Files:** `src/direction_engine_v3/evaluation/five_minute_trainer.py`, `tests/unit/test_audit_wave3_trainer_acceptance.py`
- **Before Behavior:** A mod-$2^{64}$ LCG using `state % n` collapsed to zero-width confidence intervals whenever `n` was a power of 2 (e.g., `n = 8, 16, 32`) because the low bits of power-of-2 LCGs have tiny periods, and bootstrap uncertainty was not gated in `GO` decisions.
- **After Behavior:** Replaced with seedable `random.Random(seed_int)` circular moving block bootstrap (`block_length = max(2, min(n // 2, round(n ** (1/3))))`) to preserve local serial dependence across consecutive 5m windows; persisted `uncertainty` in JSON and Markdown reports; gated `GO` on `status == "OK"`, `realized_ev_p50 > 0`, and `positive_ev_fraction >= 0.65`.
- **Verification:** `tests/unit/test_audit_wave3_trainer_acceptance.py` proves non-zero CI width for `n = 8, 16, 32` mixed trade returns, deterministic reproducibility by seed, and `NO_GO` when uncertainty fails.

#### `F11` — Strictly Matched Model vs CLOB Benchmark
- **Verdict:** `CONFIRMED` | **Status:** `VERIFIED`
- **Start / Fix Commit:** `b8f5239` -> `585a077`
- **Changed Files:** `src/direction_engine_v3/evaluation/five_minute_trainer.py`, `tests/unit/test_audit_wave3_trainer_acceptance.py`
- **Before Behavior:** Model metrics computed over all rows were compared against CLOB metrics computed over only the subset of rows with CLOB implied probabilities, biasing Brier/LogLoss skill comparisons.
- **After Behavior:** `evaluate_two_sided` and `_evaluate_fold` compute `brier_skill_vs_clob` and `logloss_delta_vs_clob` strictly on exact paired `(condition_id, target, observed_at)` rows where both model and CLOB probabilities exist. Overall metrics, matched metrics, `matched_clob_count`, `excluded_from_clob_count`, and `clob_coverage` are reported separately; missing CLOB coverage fails closed (`INSUFFICIENT_CLOB_BENCHMARK_COVERAGE`).
- **Verification:** `tests/unit/test_audit_wave3_trainer_acceptance.py` proves unmatched rows cannot manufacture positive CLOB skill.

#### `F12` — Post-Filter Holdout Minimum & Leakage-Free CV Feature Selection
- **Verdict:** `CONFIRMED` | **Status:** `VERIFIED`
- **Start / Fix Commit:** `b8f5239` -> `585a077`
- **Changed Files:** `src/direction_engine_v3/evaluation/five_minute_trainer.py`, `tests/unit/test_audit_wave3_trainer_acceptance.py`
- **Before Behavior:** `min(minimum_final_conditions, len(final_target_examples))` allowed tiny post-filter checkpoint subsets (e.g., 2 rows) to satisfy the holdout minimum whenever the global holdout was large; feature selection ran across all dev data outside CV folds.
- **After Behavior:** Enforces `len(eval_condition_ids) >= minimum_final_conditions` and presence of both outcome classes AFTER checkpoint & feature filtering; moves `_select_dev_feature_names` strictly inside each CV fold's training split; enforces minimum post-filter CV validation fold size (`>= 3` and both classes); final holdout remains isolated from model, checkpoint, and threshold selection.
- **Verification:** `tests/unit/test_audit_wave3_trainer_acceptance.py` confirms a large global holdout with only 2 rows at the selected checkpoint fails closed with `INSUFFICIENT_FINAL_HOLDOUT`.

---

### Wave 4 — Runtime Policy & Burn-In Evaluation (`2ad77ce4893c86fe8b05dc58f9669fd910569a7a`)

#### `F03` — Burn-In Model Attribution Without Data Deletion
- **Verdict:** `CONFIRMED` | **Status:** `VERIFIED`
- **Start / Fix Commit:** `b8f5239` -> `2ad77ce`
- **Changed Files:** `src/direction_engine_v3/evaluation/five_minute_burn_in.py`, `src/direction_engine_v3/models/governance.py`, `src/direction_engine_v3/models/promotion_store.py`, `src/direction_engine_v3/shadow/daemon.py`, `tests/unit/test_audit_wave4_runtime_burnin.py`, `tests/unit/test_stage5_burn_in_observability.py`
- **Before Behavior:** Burn-in evaluation aggregated all historical 5m paper trades for an asset regardless of model checksum, promotion ID, decision policy, or freeze timestamp, allowing prior models' profits to qualify a newly promoted model.
- **After Behavior:** Persists `model_artifact_checksum`, `promotion_id`, `promoted_at`, `model_frozen_at`, `selected_checkpoint`, `checkpoint_tolerance_seconds`, and `decision_policy` on every directional trade snapshot. Burn-in filters positive acceptance metrics strictly to records matching the active artifact checksum, model ID, promotion ID, policy, and post-freeze/post-promotion timestamp. Legacy or unattributable rows are preserved untouched in SQLite and explicitly reported via `excluded_trade_count` and `excluded_trade_reasons`.
- **Verification:** `tests/unit/test_audit_wave4_runtime_burnin.py` confirms old/wrong-checksum/pre-freeze/policy-mismatched trades are excluded from positive burn-in evidence without modifying SQLite.

#### `F04` — Fail-Closed `INSUFFICIENT_EVIDENCE` Burn-In Verdict
- **Verdict:** `CONFIRMED` | **Status:** `VERIFIED`
- **Start / Fix Commit:** `b8f5239` -> `2ad77ce`
- **Changed Files:** `src/direction_engine_v3/evaluation/five_minute_burn_in.py`, `tests/unit/test_audit_wave4_runtime_burnin.py`, `tests/unit/test_stage5_burn_in_observability.py`
- **Before Behavior:** Missing CLOB benchmark/skill, missing calibration probabilities, or incomplete sample evidence could pass sub-gates or avoid failing closed.
- **After Behavior:** Introduced explicit `INSUFFICIENT_EVIDENCE` verdict and gate result. Missing CLOB benchmark/skill/coverage, missing or incomplete probability/Brier coverage, unpromoted models, or insufficient settled sample size produce `INSUFFICIENT_EVIDENCE` (never `PASS` or `GO_PAPER_CANDIDATE`). Report generation is strictly read-only (`real_order_submission=False`, never alters execution permissions).
- **Verification:** `tests/unit/test_audit_wave4_runtime_burnin.py` verifies `INSUFFICIENT_EVIDENCE` on missing CLOB benchmark, missing probabilities, unpromoted status, and small samples.

#### `F08` — Runtime Checkpoint & Policy Enforcement
- **Verdict:** `CONFIRMED` | **Status:** `VERIFIED`
- **Start / Fix Commit:** `b8f5239` -> `2ad77ce`
- **Changed Files:** `src/direction_engine_v3/models/artifact_v2.py`, `src/direction_engine_v3/strategies/directional/strategy.py`, `src/direction_engine_v3/shadow/daemon.py`, `tests/unit/test_audit_wave4_runtime_burnin.py`, `tests/unit/test_stage3_registry_promotion_runtime.py`
- **Before Behavior:** A model trained and validated at `selected_checkpoint=60s` could generate trades at arbitrary TTEs (e.g., `270s` remaining) and ignore the artifact's `decision_policy` thresholds.
- **After Behavior:** Added `checkpoint_tolerance_seconds` (default `12.0`) to `FiveMinRuntimeArtifact` and `target_checkpoint_seconds` / `checkpoint_tolerance_seconds` to `DirectionalPolicy`, abstaining with `CHECKPOINT_WINDOW_MISMATCH` outside `[selected_checkpoint - tolerance, selected_checkpoint + tolerance]`. Daemon `_evaluate_directional` applies the active artifact's `min_net_edge`, `uncertainty_buffer`, `selected_checkpoint`, and `checkpoint_tolerance_seconds`.
- **Verification:** `tests/unit/test_audit_wave4_runtime_burnin.py` proves a `60s` model abstains at `270s` remaining and trades only inside `60s ± tolerance`.

---

### Wave 5 — Paper Execution, Sizing, Risk & Storage Integrity (`a06d527d61d496846d0657e4d7b95bb481b5e76d`)

#### `F05` — Real Entry Clock Verification & Separate Lifecycle Timestamps
- **Verdict:** `CONFIRMED` | **Status:** `VERIFIED`
- **Start / Fix Commit:** `b8f5239` -> `a06d527`
- **Changed Files:** `src/direction_engine_v3/shadow/daemon.py`, `src/direction_engine_v3/storage/paper.py`, `src/direction_engine_v3/execution/paper.py`, `tests/unit/test_audit_wave5_execution_risk.py`
- **Before Behavior:** Risk and execution pathways evaluated expiry, book freshness, and fee freshness against `state.observed_at` instead of actual entry wall time, allowing expired candidates or stale books/fees to execute when processing lag elapsed.
- **After Behavior:** Both `_execute_directional_paper` and `_execute_structural_paper` evaluate entry against `entry_checked_at = self._clock.utc_now()`, reject expired candidates (`CANDIDATE_EXPIRED_BEFORE_ENTRY`), re-verify book and fee freshness at `entry_checked_at` (`STALE_BOOK_OR_FEE_AT_ENTRY`), pass `entry_checked_at` into `summary`, `route_opportunities`, `_portfolio_state_from_paper`, and `_risk_decision(assessed_at=entry_checked_at)`, check `submitted_at` before submission (`CANDIDATE_EXPIRED_BEFORE_SUBMIT`), and persist distinct `observed_at`, `decision_at`, `submitted_at`, and `filled_at` timestamps in both SQLite columns and `payload_json`.
- **Verification:** `tests/unit/test_audit_wave5_execution_risk.py` verifies all three cases directly through `ShadowDaemon._evaluate_directional` with a stepping clock.

#### `F06` — Minimum Order Shares, Step Quantization, Re-Simulation & EV Fix
- **Verdict:** `CONFIRMED` | **Status:** `VERIFIED`
- **Start / Fix Commit:** `b8f5239` -> `a06d527`
- **Changed Files:** `src/direction_engine_v3/risk/sizing.py`, `src/direction_engine_v3/shadow/daemon.py`, `tests/unit/test_audit_wave5_execution_risk.py`, `tests/unit/test_stage4_underdog_kelly_risk.py`
- **Before Behavior:** Kelly sizing did not enforce venue `minimum_order_size` or share `size_step` quantization, did not re-simulate multi-level book depth after resizing, and divided `expected_net_value` by cost a second time.
- **After Behavior:** `size_binary_fractional_kelly` accepts `minimum_order_shares` and `size_step` (`ROUND_DOWN` quantization, failing closed with `KELLY_STAKE_BELOW_MIN_ORDER_SIZE` if below venue minimum). Daemon `_execute_directional_paper` computes true risk budget (`min(spendable, max_stake, reduced_stake_cap)`), quantizes shares to `0.01`, re-simulates `simulate_depth` at the final share quantity (enforcing `fill_fraction == 1` and budget step-down if deeper levels raise cost), re-checks `final_net_edge >= min_net_edge` (`NET_EDGE_BELOW_MINIMUM_AFTER_RESIZE`), and computes `expected_net_value = final_net_edge * execution_quantity` without double division.
- **Verification:** `tests/unit/test_audit_wave5_execution_risk.py` verifies min-order rejection, step quantization, multi-level re-simulation edge-degradation abstain, and exact `expected_net_value`.

#### `F07` — UTC Day-Bounded Daily Loss Limit
- **Verdict:** `CONFIRMED` | **Status:** `VERIFIED`
- **Start / Fix Commit:** `b8f5239` -> `a06d527`
- **Changed Files:** `src/direction_engine_v3/storage/paper.py`, `src/direction_engine_v3/shadow/daemon.py`, `tests/unit/test_audit_wave5_execution_risk.py`
- **Before Behavior:** Risk daily loss limit read cumulative all-time `realized_pnl`, allowing prior days' gains to mask today's losses (or prior days' losses to distort subsequent UTC days).
- **After Behavior:** `SQLitePaperRepository.summary(now=...)` computes UTC-day-bounded (`[00:00Z, +24h)`) `realized_pnl_today`, `directional_realized_pnl_today`, `structural_realized_pnl_today`, and `daily_pnl_utc_day` by settlement timestamp (`settled_at`), completely separate from cumulative `realized_pnl` and `maximum_drawdown`. `_portfolio_state_from_paper` feeds daily settled PnL into the risk engine.
- **Verification:** `tests/unit/test_audit_wave5_execution_risk.py` proves `+$20.00` settled yesterday does NOT mask `-$5.00` settled today (`DAILY_LOSS_LIMIT` triggered despite `+$15.00` cumulative PnL) and resets cleanly on the next UTC day.

#### `EXTRA-1` — Reject Partial Fills as Executable Research Pricing
- **Verdict:** `CONFIRMED` | **Status:** `VERIFIED`
- **Start / Fix Commit:** `b8f5239` -> `a06d527`
- **Changed Files:** `src/direction_engine_v3/shadow/daemon.py`, `src/direction_engine_v3/evaluation/five_minute_trainer.py`, `src/direction_engine_v3/evaluation/five_minute_burn_in.py`, `src/direction_engine_v3/evaluation/sol5m_go_no_go.py`, `src/direction_engine_v3/evaluation/sol5m_prospective.py`, `tests/unit/test_audit_wave5_execution_risk.py`
- **Before Behavior:** Research pricing helpers and offline evaluators accepted `all_in_cost_per_share` even when book depth only partially filled (`fill_fraction < 1`), overstating executable pricing coverage.
- **After Behavior:** `_pricing_cost_payload` and `_pricing_cost_float` return `None` when `fill_fraction != 1`; `_prospective_side_pricing_reason` returns `"PARTIAL_FILL_DEPTH_INSUFFICIENT"`; `_checkpoint_valuation_pricing` persists `up_fill_fraction`/`down_fill_fraction`; `TwoSidedValuation.both_sides_priced`, `five_minute_burn_in._read_corpus_5m_stats`, `sol5m_go_no_go._extract_executable_cost`, and `sol5m_prospective` all reject partial fills (`< 1.0 - 1e-9`).
- **Verification:** `tests/unit/test_audit_wave5_execution_risk.py` verifies partial fill (`0.4`) rejection across daemon helpers and all four evaluator modules.

#### `EXTRA-2` — Atomic Execution + Trade Snapshot Persistence & Migration
- **Verdict:** `CONFIRMED` | **Status:** `VERIFIED`
- **Start / Fix Commit:** `b8f5239` -> `a06d527`
- **Changed Files:** `src/direction_engine_v3/storage/paper.py`, `src/direction_engine_v3/execution/paper.py`, `src/direction_engine_v3/shadow/daemon.py`, `tests/unit/test_audit_wave5_execution_risk.py`
- **Before Behavior:** `paper_executions` / `audit_events` and `paper_trade_snapshots` were written in separate SQLite transactions, creating a crash window that could leave orphaned execution records without a corresponding trade snapshot.
- **After Behavior:** Added `SQLitePaperRepository.save_execution_and_trade_snapshot_once` (`BEGIN IMMEDIATE` single transaction) and `PaperGateway.execute_with_trade_snapshot`, wired into both directional and structural paper execution paths in `ShadowDaemon`.
- **Verification:** `tests/unit/test_audit_wave5_execution_risk.py` injects a SQLite `BEFORE INSERT ON paper_trade_snapshots` abort trigger and confirms 0 rows remain in `paper_executions`, `audit_events`, and `paper_trade_snapshots`.

---

## 4. SQLite Schema Migration & Backward Compatibility

- **Modified Table:** `paper_trade_snapshots` in `src/direction_engine_v3/storage/paper.py`
- **Additive Columns:** `decision_at TEXT`, `submitted_at TEXT`, `filled_at TEXT` (all nullable)
- **Migration Mechanism:** Idempotent `_migrate_paper_trade_snapshots(connection)` executed inside `SQLitePaperRepository.initialize()`, inspecting `PRAGMA table_info(paper_trade_snapshots)` and issuing `ALTER TABLE ... ADD COLUMN` only for missing columns.
- **Data Preservation:** Zero `DROP`, `DELETE`, `TRUNCATE`, or DB reset operations. All pre-existing legacy rows are retained intact with `NULL` values in the new timestamp columns and remain readable via `repo.trades()` and `repo.summary()`. Re-running `initialize()` multiple times is verified idempotent in `test_extra2_additive_migration_is_idempotent_and_preserves_legacy_rows`.

---

## 5. Round-2 Independent Re-Audit Hardening (`44672baf5b9223a8b00e107f75944f769ecdee1c`)

Following independent re-audit of commit `6cc5fdc`, 11 residual edge-case counterexamples and post-Nov 2026 official Polymarket contract changes were confirmed and closed in commit `44672ba` (verified by `tests/unit/test_audit_round2_remediation.py`):

| ID | Residual Counterexample Closed in `44672ba` |
|---|---|
| `F01` | `BinanceLocalOrderBook.apply_snapshot` ignores delayed REST snapshots when already `SYNCHRONIZED` at a newer `last_update_id` (`101` cannot roll back to `100`; tracked via `stale_snapshots_ignored`). |
| `F15` | `DirectionalCheckpointLabeler` separates `OfficialSettlementStatus.SETTLEMENT_BLOCKED` (transient `CLOB_CONDITION_NOT_FOUND` / `GAMMA_MARKET_ID_NOT_FOUND` -> exponential retry backoff) from genuine `OfficialSettlementStatus.VOID` (`TERMINAL_VOID`) and permanent missing `market_id` (`TERMINAL_INVALID`). |
| `F04` | `five_minute_burn_in._audit_single_asset` now requires non-`None` `matched_clob_count > 0` and finite `0.30 <= clob_coverage <= 1.0`; missing or `NaN` CLOB coverage always fails closed (`INSUFFICIENT_EVIDENCE`). |
| `F03` | `five_minute_burn_in._trade_attribution_exclusion_reason` validates `model_version`, `target_checkpoint_seconds`/`selected_checkpoint`, `checkpoint_tolerance_seconds`, and upper timestamp bounds `trade_ts <= report_now` and `settled_at <= report_now` (`CHECKPOINT_POLICY_MISMATCH`, `AFTER_REPORT_TIMESTAMP`, `SETTLED_AFTER_REPORT_TIMESTAMP`). |
| `F05` | `ShadowDaemon._execute_directional_paper` aligns entry `max_book_age` with `_RISK_MAX_BOOK_AGE` (`15s`) and re-verifies book (`<= 15s`) and fee (`<= 30s`) freshness at `submitted_at` (`STALE_BOOK_OR_FEE_BEFORE_SUBMIT`); same submit-time freshness check added to `_execute_structural_paper`. |
| `F08` | `ShadowDaemon._execute_directional_paper` re-verifies artifact `target_checkpoint_seconds ± checkpoint_tolerance_seconds` at both `entry_checked_at` and `submitted_at` (`CHECKPOINT_WINDOW_MISMATCH_BEFORE_SUBMIT`, blocking `47s < 48s`). |
| `F16` | `SQLiteDirectionalCorpusRepository._accumulate_feature_quality`, `checkpoint_quality_report`, and `_is_training_ready_payload` check `generated_at <= observed_at` and `source_ts <= observed_at`, blocking `TRAINING_READY` (`DATA_INTEGRITY_BLOCKED`) whenever features are timestamped after `observed_at`. |
| `EXTRA-1` | All offline evaluators (`five_minute_trainer.TwoSidedValuation`, `five_minute_burn_in._read_corpus_5m_stats`, `sol5m_go_no_go._extract_executable_cost`, `sol5m_prospective`, and `checkpoint_quality_report`) require explicit finite `fill_fraction == 1.0` (rejecting missing and `NaN` values). |
| `F17` | `adapters/chainlink/polybolt.py` updated to the post-`2026-11-30T00:00:00Z` official PolyBolt schema: subscribe filter sends `"provider": "chainlink"` (replacing `"source"`), `PolyBoltCredentials` + `polybolt_auth_frame` require and send redacted `chainlink_api_key` (`POLYBOLT_CHAINLINK_API_KEY` / `CHAINLINK_API_KEY`), and frame parser validates `"provider"`/`"source"` agreement. Live authenticated WS connectivity remains `BLOCKED` in this offline sandbox without live credentials. |
| `F02` | `adapters/polymarket/market_data.py` updated to the official post-`2026-11-20T23:59:00Z` Polymarket crypto fee schedule: `0.05` (`exponent=1`) for BTC 5m/15m, `0.01` (`exponent=1`) for all other crypto markets (ETH/SOL/XRP 5m/15m/1h and BTC 1h), failing closed (`MarketDataSchemaError`) if `asset` or `horizon` is omitted post-cutover; wired from `ShadowDaemon._parse_fee_rate`. |
| `F10-SOL` | Replaced legacy mod-$2^{64}$ LCG `_lcg_next` in `evaluation/sol5m_go_no_go.py` with seedable `random.Random` circular moving block bootstrap (non-collapsing for power-of-2 sample sizes such as `n = 16`). |

---

## 6. Verification Commands & Real Results

Executed on branch `fix/stage1-5-audit-remediation` at code commit `44672baf5b9223a8b00e107f75944f769ecdee1c` (docs-only follow-up commit updates `docs/AUDIT_REMEDIATION.md` and `docs/PHASE_STATUS.md`):

- `bash -n deploy/aws/paper_deploy.sh` -> exit `0`
- `python3 -m compileall -q src scripts tests` -> exit `0`
- `python3 -m pytest -q --tb=short` -> `604 passed, 1 skipped in 225.95s (0:03:45)` (`1 skipped`: `tests/security/test_v3151_ssm_bridge.py:16`, Windows PowerShell-specific on Linux)
- `python3 -m ruff check .` -> `All checks passed!`
- `python3 -m mypy src` -> `Success: no issues found in 103 source files`
- `git diff --check feat/stage1-5m-data-features..HEAD` -> exit `0` (clean)
