#!/usr/bin/env bash
set -euo pipefail

EXPECTED_SHA="${1:?expected git SHA is required}"
PROJECT_DIR="${2:-/home/ubuntu/direction-engine-v3}"
PY="$PROJECT_DIR/.venv/bin/python"
DEPLOY_STATE_DIR="/var/lib/direction-engine-v3/deploy"
LEGACY_DEPLOY_STATE_DIR="$PROJECT_DIR/runtime/deploy"
PAPER_ARCHIVE_DIR="$PROJECT_DIR/runtime/archive"
DEPLOY_RESULT="$DEPLOY_STATE_DIR/github-paper-deploy-result.json"
STAGE="start"
DEPLOY_STARTED_AT="$(date -u +%FT%TZ)"
PREVIOUS_SHA=""
PRE_DEPLOY_BACKUP_DIR=""
PRE_DEPLOY_BACKUP_MANIFEST=""
ORPHAN_SHADOW_DAEMON_COUNT=0
ORPHAN_SHADOW_DAEMON_CLEANED=0
ORPHAN_SHADOW_DAEMON_KILLED=0
SHADOW_EVIDENCE_RETENTION_HOURS="${SHADOW_EVIDENCE_RETENTION_HOURS:-24}"
KEEP_PRE_DEPLOY_BACKUPS="${KEEP_PRE_DEPLOY_BACKUPS:-1}"
MIN_FREE_DISK_HEADROOM_BYTES="${MIN_FREE_DISK_HEADROOM_BYTES:-1073741824}"

PROJECT_UNITS=(
  "direction-engine-v3-shadow.service"
  "direction-engine-v3-dashboard.service"
  "direction-engine-v3-shadow-report.service"
  "direction-engine-v3-shadow-report.timer"
)

log() {
  printf '[%s] %s\n' "$(date -u +%FT%TZ)" "$*"
}

run_ubuntu() {
  sudo -H -u ubuntu bash -lc "cd '$PROJECT_DIR' && $*"
}

run_ubuntu_python() {
  sudo -H -u ubuntu bash -lc "cd '$PROJECT_DIR' && PYTHONPATH='$PROJECT_DIR/src' '$PY' -"
}

deploy_git_status() {
  run_ubuntu "git status --short -- . ':(exclude)runtime/archive' ':(exclude)runtime/model_artifacts'"
}

dump_failure_context() {
  local exit_code="$1"
  log "DEPLOY_FAILED stage=$STAGE exit_code=$exit_code expected_sha=$EXPECTED_SHA deploy_started_at=$DEPLOY_STARTED_AT"
  for unit in "${PROJECT_UNITS[@]}"; do
    systemctl show -p Id -p ActiveState -p SubState -p MainPID -p NRestarts -p InvocationID "$unit" || true
    systemctl --no-pager --full status "$unit" || true
    journalctl -u "$unit" --since "$DEPLOY_STARTED_AT" --no-pager -n 120 || true
  done
}

trap 'dump_failure_context "$?"' ERR

require_safe_environment() {
  STAGE="preflight"
  test -d "$PROJECT_DIR"
  test -x "$PY"
  case "$EXPECTED_SHA" in
    (*[!0-9a-fA-F]* | "" ) echo "Invalid expected SHA: $EXPECTED_SHA" >&2; exit 10 ;;
  esac

  cleanup_legacy_deploy_state
  cd "$PROJECT_DIR"
  local dirty_status
  dirty_status="$(deploy_git_status)"
  if [ "$dirty_status" != "" ]; then
    echo "Project working tree is dirty; refusing exact-SHA deploy" >&2
    printf '%s\n' "$dirty_status"
    exit 11
  fi
  mkdir -p "$DEPLOY_STATE_DIR"
  PREVIOUS_SHA="$(run_ubuntu "git rev-parse HEAD")"
  log "PRE_DEPLOY_SHA previous_sha=$PREVIOUS_SHA expected_sha=$EXPECTED_SHA"
}

cleanup_legacy_deploy_state() {
  if [ ! -e "$LEGACY_DEPLOY_STATE_DIR" ] && [ ! -L "$LEGACY_DEPLOY_STATE_DIR" ]; then
    return 0
  fi

  local project_real runtime_real legacy_real expected_legacy
  project_real="$(realpath -e "$PROJECT_DIR")"
  runtime_real="$(realpath -e "$project_real/runtime")"
  legacy_real="$(realpath -e "$LEGACY_DEPLOY_STATE_DIR")"
  expected_legacy="$runtime_real/deploy"

  if [ -z "$project_real" ] || [ -z "$runtime_real" ] || [ -z "$legacy_real" ] \
    || [ "$legacy_real" != "$expected_legacy" ] \
    || [ "$legacy_real" = "/" ] \
    || [ "$legacy_real" = "$project_real" ] \
    || [ "$legacy_real" = "$runtime_real" ]; then
    echo "Refusing unsafe legacy deploy-state cleanup: $LEGACY_DEPLOY_STATE_DIR" >&2
    exit 13
  fi

  log "removing known legacy deploy state: $legacy_real"
  rm -rf -- "$legacy_real"
}

checkout_exact_sha() {
  STAGE="git-checkout"
  run_ubuntu "git fetch --prune origin"
  run_ubuntu "git cat-file -e '$EXPECTED_SHA^{commit}'"
  run_ubuntu "git checkout --detach '$EXPECTED_SHA'"
  run_ubuntu "git branch -f main '$EXPECTED_SHA'"
  run_ubuntu "git checkout main"
  DEPLOYED_SHA="$(run_ubuntu "git rev-parse HEAD")"
  if [ "$DEPLOYED_SHA" != "$EXPECTED_SHA" ]; then
    echo "Deployed SHA mismatch: deployed=$DEPLOYED_SHA expected=$EXPECTED_SHA" >&2
    exit 12
  fi
}

install_dependencies_if_needed() {
  STAGE="dependencies"
  local current_hash previous_hash hash_file
  hash_file="$DEPLOY_STATE_DIR/requirements.sha256"
  current_hash="$(
    run_ubuntu "sha256sum pyproject.toml requirements.txt requirements-dev.txt requirements-live.txt 2>/dev/null | sha256sum | awk '{print \$1}'"
  )"
  previous_hash=""
  if [ -f "$hash_file" ]; then
    previous_hash="$(cat "$hash_file")"
  fi
  if [ "$current_hash" != "$previous_hash" ]; then
    run_ubuntu "$PY -m pip install --upgrade pip"
    run_ubuntu "$PY -m pip install -r requirements-dev.txt"
    printf '%s\n' "$current_hash" > "$hash_file"
    chown ubuntu:ubuntu "$hash_file"
  else
    log "dependency hash unchanged; skipping pip install"
  fi
}

validate_on_vps() {
  STAGE="vps-validation"
  run_ubuntu "$PY --version"
  run_ubuntu_python <<'PY'
import sys
if sys.version_info[:2] != (3, 12):
    raise SystemExit(f'Python must be 3.12.x, got {sys.version}')
PY
  run_ubuntu "$PY -m compileall src tests"
  run_ubuntu "$PY -m pytest tests/unit/test_v31531_structural_runtime.py tests/unit/test_v31531_diagnostics.py tests/security/test_shadow_security.py tests/security/test_github_actions_cicd.py -q"
  run_ubuntu "$PY -m ruff check ."
  run_ubuntu "$PY -m mypy src"
  run_ubuntu "git diff --check"
}

install_project_units() {
  STAGE="systemd-install"
  for unit in "${PROJECT_UNITS[@]}"; do
    test -f "$PROJECT_DIR/deploy/systemd/$unit"
    install -m 0644 "$PROJECT_DIR/deploy/systemd/$unit" "/etc/systemd/system/$unit"
  done
  systemctl daemon-reload
  systemctl enable direction-engine-v3-dashboard.service
  systemctl enable direction-engine-v3-shadow.service
  systemctl enable direction-engine-v3-shadow-report.timer
}

ensure_runtime_writable_by_service_user() {
  STAGE="runtime-ownership"
  local runtime_dir="$PROJECT_DIR/runtime"
  local data_dir="$runtime_dir/data"
  local reports_dir="$runtime_dir/reports"
  local logs_dir="$runtime_dir/logs"
  install -d -o ubuntu -g ubuntu "$runtime_dir" "$data_dir" "$reports_dir" "$logs_dir" "$PAPER_ARCHIVE_DIR"
  find "$data_dir" -maxdepth 1 -type f \
    \( -name '*.sqlite3' -o -name '*.sqlite3-journal' -o -name '*.sqlite3-wal' -o -name '*.sqlite3-shm' \) \
    -exec chown ubuntu:ubuntu {} +
}

compact_shadow_evidence_before_backup() {
  STAGE="shadow-evidence-compact"
  sudo -H -u ubuntu bash -lc "cd '$PROJECT_DIR' && '$PY' - '$PROJECT_DIR/runtime/data/shadow_evidence.sqlite3' '$SHADOW_EVIDENCE_RETENTION_HOURS' '$MIN_FREE_DISK_HEADROOM_BYTES'" <<'PY'
import json
import shutil
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

db_path = Path(sys.argv[1])
retention_hours = float(sys.argv[2])
min_headroom_bytes = int(sys.argv[3])

if not db_path.is_file() or retention_hours <= 0:
    print(
        "SHADOW_EVIDENCE_COMPACTED "
        + json.dumps(
            {
                "status": "SKIPPED_NOT_APPLICABLE",
                "exists": db_path.is_file(),
                "retention_hours": retention_hours,
            },
            sort_keys=True,
        )
    )
    raise SystemExit(0)

bytes_before = db_path.stat().st_size
cutoff = (datetime.now(timezone.utc) - timedelta(hours=retention_hours)).isoformat()
preserved_types = ("REAL_SHADOW_CYCLE", "PAPER_SETTLEMENT_SCAN")
deleted_rows = 0
vacuumed = False
vacuum_status = "NOT_NEEDED"

conn = sqlite3.connect(str(db_path), timeout=30.0)
try:
    tables = {
        str(row[0])
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
    }
    if "shadow_events" in tables:
        protected_ids = []
        for event_type in preserved_types:
            row = conn.execute(
                "SELECT event_id FROM shadow_events WHERE event_type=? ORDER BY observed_at DESC LIMIT 1",
                (event_type,),
            ).fetchone()
            if row is not None:
                protected_ids.append(str(row[0]))

        if protected_ids:
            placeholders = ",".join("?" for _ in protected_ids)
            cursor = conn.execute(
                f"DELETE FROM shadow_events WHERE observed_at < ? AND event_id NOT IN ({placeholders})",
                (cutoff, *protected_ids),
            )
        else:
            cursor = conn.execute(
                "DELETE FROM shadow_events WHERE observed_at < ?",
                (cutoff,),
            )
        deleted_rows = max(0, int(cursor.rowcount or 0))
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_shadow_events_observed ON shadow_events(observed_at ASC)"
        )
        conn.commit()

    page_count_row = conn.execute("PRAGMA page_count;").fetchone()
    freelist_row = conn.execute("PRAGMA freelist_count;").fetchone()
    page_count = int(page_count_row[0] or 0) if page_count_row else 0
    freelist_count = int(freelist_row[0] or 0) if freelist_row else 0
    freelist_ratio = (freelist_count / page_count) if page_count > 0 else 0.0
    vacuum_needed = deleted_rows > 0 or freelist_ratio >= 0.20

    if vacuum_needed:
        free_bytes = shutil.disk_usage(db_path.parent).free
        required_bytes = bytes_before + min_headroom_bytes
        if free_bytes >= required_bytes:
            conn.execute("VACUUM;")
            integrity_rows = conn.execute("PRAGMA integrity_check;").fetchall()
            if integrity_rows != [("ok",)]:
                print(
                    json.dumps(
                        {
                            "status": "SHADOW_EVIDENCE_COMPACT_INTEGRITY_FAILED",
                            "integrity_check": "; ".join(str(r[0]) for r in integrity_rows),
                        },
                        sort_keys=True,
                    ),
                    file=sys.stderr,
                )
                raise SystemExit(28)
            vacuumed = True
            vacuum_status = "VACUUMED"
        else:
            vacuum_status = "SHADOW_EVIDENCE_COMPACT_SKIPPED_LOW_DISK"
finally:
    conn.close()

bytes_after = db_path.stat().st_size
print(
    "SHADOW_EVIDENCE_COMPACTED "
    + json.dumps(
        {
            "bytes_before": bytes_before,
            "bytes_after": bytes_after,
            "deleted_rows": deleted_rows,
            "retention_hours": retention_hours,
            "vacuumed": vacuumed,
            "vacuum_status": vacuum_status,
        },
        sort_keys=True,
    )
)
PY
}

backup_runtime_databases_before_start() {
  STAGE="pre-deploy-backup"
  local backup_stamp prev_short
  backup_stamp="$(date -u +%Y%m%dT%H%M%SZ)"
  prev_short="${PREVIOUS_SHA:0:12}"
  if [ -z "$prev_short" ]; then
    prev_short="unknown"
  fi
  PRE_DEPLOY_BACKUP_DIR="$PAPER_ARCHIVE_DIR/pre_deploy_${backup_stamp}_${prev_short}"
  PRE_DEPLOY_BACKUP_MANIFEST="$PRE_DEPLOY_BACKUP_DIR/manifest.json"
  install -d -o ubuntu -g ubuntu "$PRE_DEPLOY_BACKUP_DIR"
  sudo -H -u ubuntu bash -lc "cd '$PROJECT_DIR' && '$PY' - '$PROJECT_DIR/runtime/data' '$PRE_DEPLOY_BACKUP_DIR' '$PREVIOUS_SHA' '$EXPECTED_SHA' '$PAPER_ARCHIVE_DIR' '$KEEP_PRE_DEPLOY_BACKUPS' '$MIN_FREE_DISK_HEADROOM_BYTES'" <<'PY'
import hashlib
import json
import shutil
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

(
    data_dir_raw,
    backup_dir_raw,
    previous_sha,
    expected_sha,
    archive_dir_raw,
    keep_backups_raw,
    min_headroom_raw,
) = sys.argv[1:]
data_dir = Path(data_dir_raw)
backup_dir = Path(backup_dir_raw)
archive_dir = Path(archive_dir_raw)
keep_backups = max(1, int(keep_backups_raw))
min_headroom_bytes = max(0, int(min_headroom_raw))
manifest_path = backup_dir / "manifest.json"


def prune_pre_deploy_dirs(keep_other_count: int, *, exclude_dir: Path) -> list[str]:
    archive_real = archive_dir.resolve()
    exclude_real = exclude_dir.resolve()
    candidates = sorted(
        entry
        for entry in archive_real.iterdir()
        if entry.is_dir()
        and entry.name.startswith("pre_deploy_")
        and entry.parent.resolve() == archive_real
        and entry.resolve() != exclude_real
    )
    remove_count = max(0, len(candidates) - keep_other_count)
    pruned: list[str] = []
    for old_dir in candidates[:remove_count]:
        shutil.rmtree(old_dir)
        pruned.append(old_dir.name)
    return pruned


db_paths = sorted(p for p in data_dir.glob("*.sqlite3") if p.is_file()) if data_dir.exists() else []
total_db_bytes = sum(p.stat().st_size for p in db_paths)
pruned_old_backups: list[str] = []

free_bytes = shutil.disk_usage(archive_dir).free
if free_bytes < total_db_bytes + min_headroom_bytes:
    pruned_old_backups.extend(prune_pre_deploy_dirs(0, exclude_dir=backup_dir))
    free_bytes = shutil.disk_usage(archive_dir).free

if free_bytes < total_db_bytes + min_headroom_bytes:
    if backup_dir.exists() and not any(backup_dir.iterdir()):
        backup_dir.rmdir()
    print(
        json.dumps(
            {
                "status": "PRE_DEPLOY_BACKUP_INSUFFICIENT_DISK",
                "free_bytes": free_bytes,
                "required_bytes": total_db_bytes + min_headroom_bytes,
                "total_db_bytes": total_db_bytes,
                "min_headroom_bytes": min_headroom_bytes,
                "pruned_old_backups": pruned_old_backups,
            },
            sort_keys=True,
        ),
        file=sys.stderr,
    )
    raise SystemExit(27)

files = []
pre_deploy_ledger_counts = {}

for src_path in db_paths:
    dst_path = backup_dir / src_path.name
    src_conn = sqlite3.connect(str(src_path), timeout=5.0)
    try:
        dst_conn = sqlite3.connect(str(dst_path))
        try:
            src_conn.backup(dst_conn)
        finally:
            dst_conn.close()
    finally:
        src_conn.close()

    verify_conn = sqlite3.connect(str(dst_path))
    try:
        integrity_rows = verify_conn.execute("PRAGMA integrity_check;").fetchall()
        integrity_ok = integrity_rows == [("ok",)]
        integrity_value = "ok" if integrity_ok else "; ".join(str(r[0]) for r in integrity_rows)
        if not integrity_ok:
            print(
                json.dumps(
                    {
                        "status": "PRE_DEPLOY_BACKUP_INTEGRITY_FAILED",
                        "file": src_path.name,
                        "integrity_check": integrity_value,
                    },
                    sort_keys=True,
                ),
                file=sys.stderr,
            )
            raise SystemExit(26)

        table_rows = verify_conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
        ).fetchall()
        table_counts = {}
        for (table_name,) in table_rows:
            quoted = '"' + str(table_name).replace('"', '""') + '"'
            cnt = verify_conn.execute(f"SELECT COUNT(*) FROM {quoted}").fetchone()
            table_counts[str(table_name)] = int(cnt[0] or 0) if cnt else 0
        pre_deploy_ledger_counts[src_path.name] = table_counts
    finally:
        verify_conn.close()

    digest = hashlib.sha256()
    with dst_path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    files.append(
        {
            "name": src_path.name,
            "bytes": dst_path.stat().st_size,
            "sha256": digest.hexdigest(),
            "integrity_check": "ok",
        }
    )

pruned_old_backups.extend(prune_pre_deploy_dirs(max(0, keep_backups - 1), exclude_dir=backup_dir))

manifest = {
    "created_at": datetime.now(timezone.utc).isoformat(),
    "previous_sha": previous_sha,
    "expected_sha": expected_sha,
    "backup_dir": str(backup_dir),
    "integrity_all_ok": True,
    "file_count": len(files),
    "files": files,
    "pruned_old_backups": pruned_old_backups,
    "pre_deploy_ledger_counts": pre_deploy_ledger_counts,
}
manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True), encoding="utf-8")
print(
    "PRE_DEPLOY_BACKUP_VERIFIED "
    + json.dumps(
        {
            "backup_dir": str(backup_dir),
            "previous_sha": previous_sha,
            "file_count": len(files),
            "files": [f["name"] for f in files],
            "pruned_old_backups": pruned_old_backups,
            "integrity_all_ok": True,
        },
        sort_keys=True,
    )
)
PY
}

stop_project_runtime_units() {
  STAGE="systemd-stop-project"
  systemctl stop direction-engine-v3-shadow-report.timer || true
  systemctl stop direction-engine-v3-shadow-report.service || true
  systemctl stop direction-engine-v3-dashboard.service || true
  systemctl stop direction-engine-v3-shadow.service || true
}

verified_orphan_shadow_pids() {
  local project_real main_pid proc pid cmdline cwd exe
  project_real="$(realpath -e "$PROJECT_DIR")"
  main_pid="$(systemctl show -p MainPID --value direction-engine-v3-shadow.service 2>/dev/null || true)"
  for proc in /proc/[0-9]*; do
    pid="${proc##*/}"
    if [ "$pid" = "$$" ] || [ "$pid" = "${main_pid:-0}" ]; then
      continue
    fi
    if [ ! -r "$proc/cmdline" ]; then
      continue
    fi
    cmdline="$(tr '\0' ' ' < "$proc/cmdline" 2>/dev/null || true)"
    case "$cmdline" in
      (*direction_engine_v3.shadow.daemon*) ;;
      (*) continue ;;
    esac
    cwd="$(readlink -f "$proc/cwd" 2>/dev/null || true)"
    exe="$(readlink -f "$proc/exe" 2>/dev/null || true)"
    if [ "$cwd" = "$project_real" ] \
      || [[ "$cmdline" == *"$PROJECT_DIR"* ]] \
      || [[ "$cmdline" == *"$PY"* ]] \
      || [[ "$exe" == "$project_real/.venv/bin/"* ]]; then
      printf '%s\n' "$pid"
    else
      log "WARN refusing non-project shadow-like process pid=$pid cwd=$cwd exe=$exe cmd=$cmdline"
    fi
  done
}

log_shadow_process_details() {
  local label="$1"
  shift || true
  if [ "$#" -eq 0 ]; then
    return 0
  fi
  log "$label count=$#"
  ps -o pid=,ppid=,user=,etimes=,cmd= -p "$@" || true
}

cleanup_orphan_shadow_daemons() {
  STAGE="orphan-shadow-daemon-cleanup"
  local pids remaining deadline
  mapfile -t pids < <(verified_orphan_shadow_pids)
  ORPHAN_SHADOW_DAEMON_COUNT="${#pids[@]}"
  if [ "${#pids[@]}" -eq 0 ]; then
    log "NO_ORPHAN_SHADOW_DAEMON"
    return 0
  fi
  log_shadow_process_details "ORPHAN_SHADOW_DAEMON_FOUND" "${pids[@]}"
  kill -TERM "${pids[@]}" || true
  deadline=$((SECONDS + 10))
  while [ "$SECONDS" -le "$deadline" ]; do
    sleep 1
    mapfile -t remaining < <(verified_orphan_shadow_pids)
    if [ "${#remaining[@]}" -eq 0 ]; then
      ORPHAN_SHADOW_DAEMON_CLEANED="$ORPHAN_SHADOW_DAEMON_COUNT"
      log "ORPHAN_SHADOW_DAEMON_CLEANED count=$ORPHAN_SHADOW_DAEMON_CLEANED signal=TERM"
      return 0
    fi
  done
  log_shadow_process_details "ORPHAN_SHADOW_DAEMON_TERM_TIMEOUT" "${remaining[@]}"
  ORPHAN_SHADOW_DAEMON_KILLED="${#remaining[@]}"
  kill -KILL "${remaining[@]}" || true
  sleep 1
  mapfile -t remaining < <(verified_orphan_shadow_pids)
  if [ "${#remaining[@]}" -ne 0 ]; then
    log_shadow_process_details "ORPHAN_SHADOW_DAEMON_CLEANUP_FAILED" "${remaining[@]}"
    exit 25
  fi
  ORPHAN_SHADOW_DAEMON_CLEANED="$ORPHAN_SHADOW_DAEMON_COUNT"
  log "ORPHAN_SHADOW_DAEMON_CLEANED count=$ORPHAN_SHADOW_DAEMON_CLEANED signal=KILL"
}

require_active_unit() {
  local unit="$1"
  local failure_exit="${2:-31}"
  if systemctl is-active --quiet "$unit"; then
    return 0
  fi
  echo "Required project unit is not active: $unit" >&2
  systemctl show -p Id -p ActiveState -p SubState -p MainPID -p NRestarts -p InvocationID "$unit" || true
  systemctl --no-pager --full status "$unit" || true
  journalctl -u "$unit" --since "$DEPLOY_STARTED_AT" --no-pager -n 120 || true
  exit "$failure_exit"
}

start_shadow_and_wait_ready() {
  STAGE="shadow-startup"
  local shadow_started_at
  shadow_started_at="$(date -u +%FT%TZ)"
  systemctl restart direction-engine-v3-shadow.service
  wait_shadow_startup_ready "$shadow_started_at"
}

start_dashboard_and_report() {
  STAGE="dashboard-report-start"
  systemctl reset-failed direction-engine-v3-dashboard.service || true
  systemctl restart direction-engine-v3-dashboard.service
  require_active_unit direction-engine-v3-dashboard.service 31
  systemctl reset-failed direction-engine-v3-shadow-report.timer direction-engine-v3-shadow-report.service || true
  if ! systemctl restart direction-engine-v3-shadow-report.timer; then
    log "WARN shadow report timer did not start during deploy; continuing with shadow/dashboard smoke"
    systemctl --no-pager --full status direction-engine-v3-shadow-report.timer || true
    journalctl -u direction-engine-v3-shadow-report.timer --since "$DEPLOY_STARTED_AT" --no-pager -n 80 || true
  fi
}

shadow_startup_ready() {
  local started_after="$1"
  sudo -H -u ubuntu bash -lc "cd '$PROJECT_DIR' && '$PY' - '$EXPECTED_SHA' '$started_after'" <<'PY'
import json
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

expected_sha, started_after_raw = sys.argv[1:]
db_path = Path("runtime/data/shadow_evidence.sqlite3")

def parse_ts(raw: str) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)

started_after = parse_ts(started_after_raw)
if started_after is None:
    print(json.dumps({"status": "INVALID_DEPLOY_START", "value": started_after_raw}))
    raise SystemExit(2)
if not db_path.exists():
    print(json.dumps({"status": "WAITING_FOR_SHADOW_DB", "path": str(db_path)}))
    raise SystemExit(1)
with sqlite3.connect(db_path, timeout=1.0) as connection:
    row = connection.execute(
        "SELECT window_id, started_at, payload_json FROM evidence_windows "
        "ORDER BY started_at DESC LIMIT 1"
    ).fetchone()
if row is None:
    print(json.dumps({"status": "WAITING_FOR_EVIDENCE_WINDOW"}))
    raise SystemExit(1)
window_id, started_at_raw, payload_json = row
started_at = parse_ts(str(started_at_raw))
payload = json.loads(str(payload_json))
fingerprint = payload.get("fingerprint", {}) if isinstance(payload, dict) else {}
code_commit = fingerprint.get("code_commit") if isinstance(fingerprint, dict) else None
result = {
    "status": "SHADOW_STARTUP_READY",
    "window_id": window_id,
    "started_at": started_at_raw,
    "code_commit": code_commit,
}
if started_at is None or started_at < started_after:
    result["status"] = "WAITING_FOR_CURRENT_EVIDENCE_WINDOW"
    print(json.dumps(result, sort_keys=True))
    raise SystemExit(1)
if code_commit != expected_sha:
    result["status"] = "WAITING_FOR_EXPECTED_SHA_EVIDENCE_WINDOW"
    print(json.dumps(result, sort_keys=True))
    raise SystemExit(1)
print(json.dumps(result, sort_keys=True))
PY
}

wait_shadow_startup_ready() {
  local started_after="$1"
  local deadline=$((SECONDS + 75))
  local last_result=""
  while [ "$SECONDS" -le "$deadline" ]; do
    if last_result="$(shadow_startup_ready "$started_after")"; then
      log "shadow startup readiness committed: $last_result"
      systemctl is-active --quiet direction-engine-v3-shadow.service
      return 0
    fi
    log "waiting for shadow startup evidence: $last_result"
    if ! systemctl is-active --quiet direction-engine-v3-shadow.service; then
      echo "Shadow service stopped before startup evidence was committed" >&2
      exit 23
    fi
    sleep 3
  done
  echo "Shadow startup evidence was not committed within bounded wait: $last_result" >&2
  exit 23
}

cycle_count() {
  run_ubuntu_python <<'PY'
from pathlib import Path
import sqlite3
path = Path('runtime/data/shadow_evidence.sqlite3')
if not path.exists():
    print(0)
else:
    with sqlite3.connect(path) as connection:
        row = connection.execute("SELECT COUNT(*) FROM shadow_events WHERE event_type='REAL_SHADOW_CYCLE'").fetchone()
    print(int(row[0] or 0))
PY
}

latest_cycle_ts() {
  run_ubuntu_python <<'PY'
from pathlib import Path
import sqlite3
path = Path('runtime/data/shadow_evidence.sqlite3')
if not path.exists():
    print('')
else:
    with sqlite3.connect(path) as connection:
        row = connection.execute("SELECT observed_at FROM shadow_events WHERE event_type='REAL_SHADOW_CYCLE' ORDER BY observed_at DESC LIMIT 1").fetchone()
    print('' if row is None else row[0])
PY
}

settlement_scan_count() {
  run_ubuntu_python <<'PY'
from pathlib import Path
import sqlite3
path = Path('runtime/data/shadow_evidence.sqlite3')
if not path.exists():
    print(0)
else:
    with sqlite3.connect(path) as connection:
        row = connection.execute("SELECT COUNT(*) FROM shadow_events WHERE event_type='PAPER_SETTLEMENT_SCAN'").fetchone()
    print(int(row[0] or 0))
PY
}

latest_settlement_scan_ts() {
  run_ubuntu_python <<'PY'
from pathlib import Path
import sqlite3
path = Path('runtime/data/shadow_evidence.sqlite3')
if not path.exists():
    print('')
else:
    with sqlite3.connect(path) as connection:
        row = connection.execute("SELECT observed_at FROM shadow_events WHERE event_type='PAPER_SETTLEMENT_SCAN' ORDER BY observed_at DESC LIMIT 1").fetchone()
    print('' if row is None else row[0])
PY
}

dump_shadow_smoke_context() {
  local reason="$1"
  local invocation_id
  invocation_id="$(systemctl show -p InvocationID --value direction-engine-v3-shadow.service 2>/dev/null || true)"
  {
    echo "SHADOW_SMOKE_FAILURE_CONTEXT reason=$reason expected_sha=$EXPECTED_SHA deploy_started_at=$DEPLOY_STARTED_AT"
    systemctl show -p Id -p ActiveState -p SubState -p MainPID -p NRestarts -p InvocationID direction-engine-v3-shadow.service || true
    if [ -n "$invocation_id" ]; then
      echo "SHADOW_CURRENT_INVOCATION_JOURNAL invocation_id=$invocation_id"
      journalctl _SYSTEMD_INVOCATION_ID="$invocation_id" --no-pager --output=short-iso-precise -n 240 || true
      echo "SHADOW_CURRENT_INVOCATION_FILTERED invocation_id=$invocation_id"
      journalctl _SYSTEMD_INVOCATION_ID="$invocation_id" --no-pager --output=short-iso-precise -n 500 \
        | grep -E 'shadow_runtime=|shadow_startup_storage=|Traceback|ERROR|STORAGE_|REAL_SHADOW|PAPER_SETTLEMENT|BUCKET_COLLECTION|SHADOW_EVENT_STORAGE_BUSY' || true
    else
      echo "SHADOW_CURRENT_INVOCATION_JOURNAL_UNAVAILABLE"
      journalctl -u direction-engine-v3-shadow.service --since "$DEPLOY_STARTED_AT" --no-pager --output=short-iso-precise -n 240 || true
    fi
  } >&2
}

wait_for_shadow_cycle_and_settlement_progress() {
  local restarts_before="$1"
  local cycles_before="$2"
  local cycle_ts_before="$3"
  local settlement_before="$4"
  local settlement_ts_before="$5"
  local deadline=$((SECONDS + 180))
  cycles_after="$cycles_before"
  cycle_ts_after="$cycle_ts_before"
  settlement_after="$settlement_before"
  settlement_ts_after="$settlement_ts_before"
  while [ "$SECONDS" -le "$deadline" ]; do
    sleep 10
    require_active_unit direction-engine-v3-shadow.service 30
    require_active_unit direction-engine-v3-dashboard.service 31
    restarts_after="$(systemctl show -p NRestarts --value direction-engine-v3-shadow.service)"
    if [ "$restarts_after" != "$restarts_before" ]; then
      dump_shadow_smoke_context "RESTART_COUNT_CHANGED"
      echo "Shadow service restart count changed during smoke" >&2
      exit 20
    fi
    cycles_after="$(cycle_count)"
    cycle_ts_after="$(latest_cycle_ts)"
    settlement_after="$(settlement_scan_count)"
    settlement_ts_after="$(latest_settlement_scan_ts)"
    if [ "$cycles_after" -gt 0 ] && [ -n "$cycle_ts_after" ] && [[ "$cycle_ts_after" > "$cycle_ts_before" ]] \
      && [ "$settlement_after" -gt 0 ] && [ -n "$settlement_ts_after" ] && [[ "$settlement_ts_after" > "$settlement_ts_before" ]]; then
      return 0
    fi
    log "waiting for shadow cycle smoke evidence: cycles=$cycles_before->$cycles_after ($cycle_ts_before->$cycle_ts_after) settlement=$settlement_before->$settlement_after ($settlement_ts_before->$settlement_ts_after)"
  done
  if [ "$cycles_after" -le 0 ] || [ -z "$cycle_ts_after" ] || [[ ! "$cycle_ts_after" > "$cycle_ts_before" ]]; then
    dump_shadow_smoke_context "REAL_SHADOW_CYCLE_NOT_ADVANCED"
    echo "Shadow daemon did not advance a REAL_SHADOW_CYCLE during smoke" >&2
    exit 21
  fi
  if [ "$settlement_after" -le 0 ] || [ -z "$settlement_ts_after" ] || [[ ! "$settlement_ts_after" > "$settlement_ts_before" ]]; then
    dump_shadow_smoke_context "PAPER_SETTLEMENT_SCAN_NOT_ADVANCED"
    echo "Shadow daemon did not advance a PAPER_SETTLEMENT_SCAN during smoke" >&2
    exit 24
  fi
}

probe_dashboard_endpoint() {
  local name="$1" url="$2" output_path="$3"
  local started_at elapsed_ms status_code curl_exit
  started_at="$(date +%s%3N)"
  set +e
  status_code="$(curl -sS --max-time 20 -o "$output_path" -w "%{http_code}" "$url" 2>"/tmp/direction-engine-v3-${name}.err")"
  curl_exit="$?"
  set -e
  elapsed_ms="$(( $(date +%s%3N) - started_at ))"
  set +e
  "$PY" - "$name" "$url" "$output_path" "/tmp/direction-engine-v3-${name}.err" "$status_code" "$curl_exit" "$elapsed_ms" <<'PY'
import json
import sys
from pathlib import Path

name, url, output_path, error_path, status_code, curl_exit, elapsed_ms = sys.argv[1:]
body_path = Path(output_path)
err_path = Path(error_path)
result = {
    "name": name,
    "url": url,
    "status_code": status_code,
    "curl_exit": int(curl_exit),
    "elapsed_ms": int(elapsed_ms),
    "bytes": body_path.stat().st_size if body_path.exists() else 0,
    "error": err_path.read_text(encoding="utf-8", errors="replace").strip()[:400]
    if err_path.exists()
    else "",
}
Path(f"/tmp/direction-engine-v3-endpoint-{name}.json").write_text(
    json.dumps(result, indent=2, sort_keys=True),
    encoding="utf-8",
)
print(json.dumps(result, sort_keys=True))
if result["curl_exit"] != 0 or not str(status_code).startswith(("2", "3")):
    raise SystemExit(1)
PY
  local probe_result="$?"
  set -e
  return "$probe_result"
}

probe_dashboard_endpoint_warn() {
  local name="$1" url="$2" output_path="$3"
  set +e
  probe_dashboard_endpoint "$name" "$url" "$output_path"
  local probe_exit="$?"
  set -e
  if [ "$probe_exit" -ne 0 ]; then
    log "RUNTIME_HEALTH_WARN dashboard_endpoint_unavailable name=$name url=$url"
  fi
  return 0
}

smoke_check() {
  STAGE="fast-smoke"
  require_active_unit direction-engine-v3-shadow.service 30
  require_active_unit direction-engine-v3-dashboard.service 31
  local restarts_before restarts_after cycles_before cycles_after cycle_ts_before cycle_ts_after
  local settlement_before settlement_after settlement_ts_before settlement_ts_after
  local chainlink_gate_status smoke_started_at runtime_health_status
  smoke_started_at="$(date -u +%FT%TZ)"
  restarts_before="$(systemctl show -p NRestarts --value direction-engine-v3-shadow.service)"
  cycles_before="$(cycle_count)"
  cycle_ts_before="$(latest_cycle_ts)"
  settlement_before="$(settlement_scan_count)"
  settlement_ts_before="$(latest_settlement_scan_ts)"
  wait_for_shadow_cycle_and_settlement_progress "$restarts_before" "$cycles_before" "$cycle_ts_before" "$settlement_before" "$settlement_ts_before"
  probe_dashboard_endpoint "root" "http://127.0.0.1:8130/" "/tmp/direction-engine-v3-dashboard.html"
  probe_dashboard_endpoint "dashboard" "http://127.0.0.1:8130/api/dashboard" "/tmp/direction-engine-v3-dashboard.json"
  probe_dashboard_endpoint "paper-summary" "http://127.0.0.1:8130/api/paper/summary" "/tmp/direction-engine-v3-paper-summary.json"
  probe_dashboard_endpoint_warn "directional" "http://127.0.0.1:8130/api/directional/status" "/tmp/direction-engine-v3-directional.json"
  probe_dashboard_endpoint_warn "shadow" "http://127.0.0.1:8130/api/shadow/status" "/tmp/direction-engine-v3-shadow.json"
  grep -q "PAPER / SHADOW" /tmp/direction-engine-v3-dashboard.html
  chainlink_gate_status="$(chainlink_gate "$smoke_started_at")"
  runtime_health_status="$chainlink_gate_status"
  run_ubuntu_python <<'PY'
from direction_engine_v3.config import APP_MODE, LIVE_AUTO_ARM, LIVE_TRADING_ENABLED
if APP_MODE != 'PAPER' or LIVE_TRADING_ENABLED or LIVE_AUTO_ARM:
    raise SystemExit('PAPER/LIVE safety defaults violated')
PY
  if [ "$runtime_health_status" = "CHAINLINK_ACCEPTED" ]; then
    runtime_health_status="RUNTIME_HEALTH_OK"
  elif [ "$runtime_health_status" = "WAITING_FOR_FRESH_PIPELINE_EVIDENCE" ]; then
    runtime_health_status="RUNTIME_HEALTH_WARN"
  else
    runtime_health_status="RUNTIME_HEALTH_BLOCKED"
  fi
  write_result "$restarts_before" "$restarts_after" "$cycles_before" "$cycles_after" "$cycle_ts_before" "$cycle_ts_after" "$smoke_started_at" "$settlement_before" "$settlement_after" "$settlement_ts_before" "$settlement_ts_after" "$runtime_health_status"
}

chainlink_gate() {
  local smoke_started_at="$1"
  "$PY" - /tmp/direction-engine-v3-directional.json /tmp/direction-engine-v3-chainlink-gate.json "$smoke_started_at" <<'PY'
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

directional_path, gate_path, smoke_started_at_raw = sys.argv[1:]

def parse_timestamp(raw):
    if not isinstance(raw, str) or not raw:
        return None
    try:
        value = raw.replace('Z', '+00:00')
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)

smoke_started_at = parse_timestamp(smoke_started_at_raw)
if smoke_started_at is None:
    raise SystemExit(f'invalid smoke start timestamp: {smoke_started_at_raw!r}')
payload = json.loads(Path(directional_path).read_text(encoding='utf-8'))
buckets = payload.get('buckets', []) if isinstance(payload, dict) else []
fresh_candidates = []
stale_candidates = []
for item in buckets:
    if not isinstance(item, dict) or not item.get('chainlink'):
        continue
    observed_raw = (
        item.get('latest_observed_at')
        or item.get('pipeline_observed_at')
        or item.get('last_observed_at')
    )
    observed_at = parse_timestamp(observed_raw)
    if observed_at is not None and observed_at >= smoke_started_at:
        fresh_candidates.append((observed_at, item))
    else:
        stale_candidates.append(
            {
                'asset': item.get('asset'),
                'horizon': item.get('horizon'),
                'observed_at': observed_raw,
            }
        )
if not fresh_candidates:
    result = {
        'status': 'WAITING_FOR_FRESH_PIPELINE_EVIDENCE',
        'smoke_started_at': smoke_started_at_raw,
        'stale_candidates': stale_candidates,
    }
    Path(gate_path).write_text(json.dumps(result, indent=2, sort_keys=True), encoding='utf-8')
    print(result['status'])
    raise SystemExit(0)
required = ('BTC', 'ETH', 'SOL', 'XRP')
fresh_assets = {
    str(item.get('asset'))
    for _observed_at, item in fresh_candidates
    if item.get('asset') is not None
}
missing_fresh_assets = [asset for asset in required if asset not in fresh_assets]
if missing_fresh_assets:
    result = {
        'status': 'WAITING_FOR_FRESH_PIPELINE_EVIDENCE',
        'smoke_started_at': smoke_started_at_raw,
        'missing_fresh_assets': missing_fresh_assets,
        'fresh_assets': sorted(fresh_assets),
        'stale_candidates': stale_candidates,
    }
    Path(gate_path).write_text(json.dumps(result, indent=2, sort_keys=True), encoding='utf-8')
    print(result['status'])
    raise SystemExit(0)
fresh_candidates.sort(key=lambda candidate: candidate[0], reverse=True)
fresh_bucket = fresh_candidates[0][1]
collector = fresh_bucket.get('chainlink', {})
per_asset = collector.get('per_asset', {}) if isinstance(collector, dict) else {}
failures = []
for asset in required:
    state = per_asset.get(asset, {}) if isinstance(per_asset, dict) else {}
    if state.get('connection') != 'connected':
        failures.append(f'{asset}:connection={state.get("connection")}')
    if state.get('subscription_status') != 'SUBSCRIBED':
        failures.append(f'{asset}:subscription_status={state.get("subscription_status")}')
    if int(state.get('parse_success_count') or 0) <= 0:
        failures.append(f'{asset}:parse_success_count={state.get("parse_success_count")}')
    if int(state.get('history_size') or 0) <= 0:
        failures.append(f'{asset}:history_size={state.get("history_size")}')
    if state.get('last_message_at') is None:
        failures.append(f'{asset}:last_message_at=null')
    if int(state.get('subscription_snapshot_count') or 0) < 1:
        failures.append(
            f'{asset}:subscription_snapshot_count={state.get("subscription_snapshot_count")}'
        )
    if not state.get('last_frame_class'):
        failures.append(f'{asset}:last_frame_class={state.get("last_frame_class")}')
status = 'CHAINLINK_ACCEPTED' if not failures else 'CHAINLINK_RUNTIME_BLOCKED'
result = {
    'status': status,
    'smoke_started_at': smoke_started_at_raw,
    'fresh_observed_at': fresh_candidates[0][0].isoformat(),
    'fresh_bucket': {
        'asset': fresh_bucket.get('asset'),
        'horizon': fresh_bucket.get('horizon'),
        'latest_observed_at': fresh_bucket.get('latest_observed_at'),
        'pipeline_observed_at': fresh_bucket.get('pipeline_observed_at'),
        'last_observed_at': fresh_bucket.get('last_observed_at'),
    },
    'required_assets': list(required),
    'failures': failures,
    'per_asset': per_asset,
}
Path(gate_path).write_text(json.dumps(result, indent=2, sort_keys=True), encoding='utf-8')
print(status)
PY
}

write_result() {
  STAGE="write-result"
  local restarts_before="$1" restarts_after="$2" cycles_before="$3" cycles_after="$4"
  local cycle_ts_before="$5" cycle_ts_after="$6"
  local smoke_started_at="$7" settlement_before="$8" settlement_after="$9"
  local settlement_ts_before="${10}" settlement_ts_after="${11}" runtime_health_status="${12}"
  local shadow_main_pid shadow_invocation_id deployed_sha_live
  shadow_main_pid="$(systemctl show -p MainPID --value direction-engine-v3-shadow.service 2>/dev/null || true)"
  shadow_invocation_id="$(systemctl show -p InvocationID --value direction-engine-v3-shadow.service 2>/dev/null || true)"
  deployed_sha_live="$(run_ubuntu "git rev-parse HEAD")"
  if [ "$deployed_sha_live" != "$EXPECTED_SHA" ]; then
    echo "Live HEAD SHA mismatch before writing result: live=$deployed_sha_live expected=$EXPECTED_SHA" >&2
    exit 12
  fi
  sudo -H -u ubuntu bash -lc "cd '$PROJECT_DIR' && '$PY' - '$PROJECT_DIR/runtime/data' '/tmp/direction-engine-v3-post-deploy-ledger.json'" <<'PY'
import json
import sqlite3
import sys
from pathlib import Path

data_dir = Path(sys.argv[1])
out_path = Path(sys.argv[2])
counts: dict[str, dict[str, int]] = {}
if data_dir.exists():
    for db_path in sorted(p for p in data_dir.glob('*.sqlite3') if p.is_file()):
        conn = sqlite3.connect(f'file:{db_path}?mode=ro', uri=True, timeout=2.0)
        try:
            tables = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
            ).fetchall()
            table_counts: dict[str, int] = {}
            for (table_name,) in tables:
                quoted = '"' + str(table_name).replace('"', '""') + '"'
                row = conn.execute(f'SELECT COUNT(*) FROM {quoted}').fetchone()
                table_counts[str(table_name)] = int(row[0] or 0) if row else 0
            counts[db_path.name] = table_counts
        finally:
            conn.close()
out_path.write_text(json.dumps(counts, indent=2, sort_keys=True), encoding='utf-8')
PY
  "$PY" - "$DEPLOY_RESULT" "$EXPECTED_SHA" "$PREVIOUS_SHA" "$deployed_sha_live" "$PRE_DEPLOY_BACKUP_MANIFEST" "$restarts_before" "$restarts_after" "$cycles_before" "$cycles_after" "$cycle_ts_before" "$cycle_ts_after" "$smoke_started_at" "$settlement_before" "$settlement_after" "$settlement_ts_before" "$settlement_ts_after" "$runtime_health_status" "$ORPHAN_SHADOW_DAEMON_COUNT" "$ORPHAN_SHADOW_DAEMON_CLEANED" "$ORPHAN_SHADOW_DAEMON_KILLED" "$shadow_main_pid" "$shadow_invocation_id" <<'PY'
import json
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

(
    path,
    expected_sha,
    previous_sha,
    deployed_sha_live,
    backup_manifest_path,
    rb,
    ra,
    cb,
    ca,
    tb,
    ta,
    smoke_started_at,
    settlement_before,
    settlement_after,
    settlement_ts_before,
    settlement_ts_after,
    runtime_health_status,
    orphan_shadow_daemon_count,
    orphan_shadow_daemon_cleaned,
    orphan_shadow_daemon_killed,
    shadow_main_pid,
    shadow_invocation_id,
) = sys.argv[1:]

def read_json(json_path: str) -> object:
    try:
        return json.loads(Path(json_path).read_text(encoding='utf-8'))
    except Exception as exc:  # noqa: BLE001
        return {'read_error': type(exc).__name__}

def collect_service_units() -> dict[str, dict[str, str]]:
    units = (
        'direction-engine-v3-shadow.service',
        'direction-engine-v3-dashboard.service',
        'direction-engine-v3-shadow-report.service',
        'direction-engine-v3-shadow-report.timer',
    )
    states: dict[str, dict[str, str]] = {}
    for unit in units:
        completed = subprocess.run(
            [
                'systemctl',
                'show',
                '-p',
                'ActiveState',
                '-p',
                'SubState',
                '-p',
                'MainPID',
                '-p',
                'NRestarts',
                unit,
            ],
            check=False,
            capture_output=True,
            text=True,
        )
        parsed: dict[str, str] = {}
        for line in completed.stdout.splitlines():
            if '=' in line:
                k, v = line.split('=', 1)
                parsed[k] = v
        states[unit] = parsed
    return states

def collect_systemd_safety_env() -> dict[str, dict[str, str]]:
    service_units = (
        'direction-engine-v3-shadow.service',
        'direction-engine-v3-dashboard.service',
        'direction-engine-v3-shadow-report.service',
    )
    keys = ('APP_MODE', 'LIVE_TRADING_ENABLED', 'LIVE_AUTO_ARM')
    observed: dict[str, dict[str, str]] = {}
    for unit in service_units:
        unit_path = Path('/etc/systemd/system') / unit
        env_map: dict[str, str] = {}
        if unit_path.exists():
            for line in unit_path.read_text(encoding='utf-8').splitlines():
                stripped = line.strip()
                if stripped.startswith('Environment='):
                    kv = stripped[len('Environment='):]
                    if '=' in kv:
                        k, v = kv.split('=', 1)
                        if k in keys:
                            env_map[k] = v
        if (
            env_map.get('APP_MODE') != 'PAPER'
            or env_map.get('LIVE_TRADING_ENABLED') != 'false'
            or env_map.get('LIVE_AUTO_ARM') != 'false'
        ):
            raise SystemExit(f'Systemd safety env violation in {unit}: {env_map!r}')
        observed[unit] = env_map
    return observed

directional = read_json('/tmp/direction-engine-v3-directional.json')
chainlink_gate = read_json('/tmp/direction-engine-v3-chainlink-gate.json')
pre_deploy_backup = read_json(backup_manifest_path) if backup_manifest_path else {}
post_deploy_ledger_counts = read_json('/tmp/direction-engine-v3-post-deploy-ledger.json')
endpoint_names = ('root', 'dashboard', 'paper-summary', 'directional', 'shadow')
endpoints = {
    name: read_json(f'/tmp/direction-engine-v3-endpoint-{name}.json')
    for name in endpoint_names
}
paper_summary = read_json('/tmp/direction-engine-v3-paper-summary.json')
shadow_status = read_json('/tmp/direction-engine-v3-shadow.json')
buckets = directional.get('buckets', []) if isinstance(directional, dict) else []
ptb_ready = [
    {
        'asset': item.get('asset'),
        'horizon': item.get('horizon'),
        'ptb_status': item.get('ptb_status'),
        'ptb_value': item.get('ptb_value'),
    }
    for item in buckets
    if isinstance(item, dict) and item.get('ptb_status') == 'PTB_READY'
]
collector = next((item for item in buckets if isinstance(item, dict) and item.get('chainlink')), {})
chainlink_gate_status = (
    chainlink_gate.get('status')
    if isinstance(chainlink_gate, dict)
    else 'CHAINLINK_RUNTIME_BLOCKED'
)
service_units = collect_service_units()
systemd_safety_env = collect_systemd_safety_env()
result = {
    'generated_at': datetime.now(timezone.utc).isoformat(),
    'status': 'DEPLOY_ACCEPTED',
    'runtime_health_status': runtime_health_status,
    'previous_sha': previous_sha,
    'deployed_sha': expected_sha,
    'deployed_sha_live': deployed_sha_live,
    'pre_deploy_backup': pre_deploy_backup,
    'post_deploy_ledger_counts': post_deploy_ledger_counts,
    'service_units': service_units,
    'systemd_safety_env': systemd_safety_env,
    'smoke_started_at': smoke_started_at,
    'app_mode': 'PAPER',
    'live_trading_enabled': False,
    'live_auto_arm': False,
    'real_order_submission': False,
    'shadow_restarts_before': rb,
    'shadow_restarts_after': ra,
    'shadow_main_pid': shadow_main_pid,
    'shadow_invocation_id': shadow_invocation_id,
    'orphan_shadow_daemon_count': int(orphan_shadow_daemon_count or 0),
    'orphan_shadow_daemon_cleaned': int(orphan_shadow_daemon_cleaned or 0),
    'orphan_shadow_daemon_killed': int(orphan_shadow_daemon_killed or 0),
    'cycle_count_before': cb,
    'cycle_count_after': ca,
    'latest_cycle_before': tb,
    'latest_cycle_after': ta,
    'settlement_scan_count_before': settlement_before,
    'settlement_scan_count_after': settlement_after,
    'latest_settlement_scan_before': settlement_ts_before,
    'latest_settlement_scan_after': settlement_ts_after,
    'dashboard_endpoints': endpoints,
    'paper_summary': paper_summary,
    'shadow_status': shadow_status,
    'chainlink': collector.get('chainlink') if isinstance(collector, dict) else {},
    'chainlink_gate': chainlink_gate,
    'chainlink_gate_status': chainlink_gate_status,
    'binance_hourly': collector.get('binance_hourly') if isinstance(collector, dict) else {},
    'ptb_ready_if_present': ptb_ready,
}
Path(path).write_text(json.dumps(result, indent=2, sort_keys=True), encoding='utf-8')
print('DIRECTION_ENGINE_V3_DEPLOY_RESULT_BEGIN')
print(json.dumps(result, sort_keys=True))
print('DIRECTION_ENGINE_V3_DEPLOY_RESULT_END')
PY
}

main() {
  require_safe_environment
  checkout_exact_sha
  install_dependencies_if_needed
  validate_on_vps
  stop_project_runtime_units
  cleanup_orphan_shadow_daemons
  ensure_runtime_writable_by_service_user
  compact_shadow_evidence_before_backup
  backup_runtime_databases_before_start
  install_project_units
  start_shadow_and_wait_ready
  start_dashboard_and_report
  smoke_check
  log "DEPLOY_PAPER_ACCEPTED expected_sha=$EXPECTED_SHA"
}

main
