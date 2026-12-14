#!/usr/bin/env bash
# Hetu V2 备份恢复与定期演练脚本
#
# 子命令：
#   1) 零风险数据库恢复演练（恢复至临时库并校验表行数，随后自动销毁临时库）：
#      ./restore_verify.sh verify-pg <YYYY-MM-DD> [--tier weekly|monthly]
#
#   2) PostgreSQL 生产库恢复（带二次确认 + 恢复前自动兜底备份 + 停写/重启/健康检查）：
#      ./restore_verify.sh restore-pg <YYYY-MM-DD> <hetu_v2|hetu> [--tier weekly|monthly]
#
#   3) Prometheus 按月/多月历史数据拉取与解压（默认解压到隔离目录供临时只读实例查询或核对）：
#      ./restore_verify.sh restore-prom [--target-dir /tmp/hetu-prom-restore] <YYYY-MM> [YYYY-MM ...]

set -euo pipefail

ENV_FILE="${BACKUP_ENV_FILE:-/home/hetu/hetu_backend_v2/.env.backup}"

usage() {
  cat <<'EOF'
Usage:
  restore_verify.sh [--env FILE] verify-pg <DATE_OR_MONTH> [--tier weekly|monthly]
  restore_verify.sh [--env FILE] restore-pg <DATE_OR_MONTH> <hetu_v2|hetu> [--tier weekly|monthly]
  restore_verify.sh [--env FILE] restore-prom [--target-dir DIR] <YYYY-MM> [YYYY-MM ...]

Examples:
  restore_verify.sh verify-pg 2026-12-20
  restore_verify.sh verify-pg 2026-12 --tier monthly
  restore_verify.sh restore-pg 2026-12-20 hetu_v2
  restore_verify.sh restore-prom 2026-10 2026-11 --target-dir /tmp/prom-restore
EOF
  exit 2
}

if [[ $# -lt 1 ]]; then
  usage
fi

if [[ "$1" == "--env" ]]; then
  ENV_FILE="$2"
  shift 2
fi

if [[ ! -f "$ENV_FILE" ]]; then
  echo "[ERROR] Missing env file: $ENV_FILE" >&2
  exit 1
fi

# shellcheck disable=SC1090
source "$ENV_FILE"

BACKUP_OSS_BUCKET="${BACKUP_OSS_BUCKET:?BACKUP_OSS_BUCKET is required}"
BACKUP_OSS_ENDPOINT="${BACKUP_OSS_ENDPOINT:-oss-cn-chengdu-internal.aliyuncs.com}"
OSSUTIL_BIN="${OSSUTIL_BIN:-/usr/local/bin/ossutil}"
OSSUTIL_CONFIG="${OSSUTIL_CONFIG:-/home/hetu/.ossutilconfig}"
PG_CONTAINER="${PG_CONTAINER:-hetu-backend-postgres-1}"
PG_USER="${PG_USER:-hetu}"
API_V2_CONTAINER="${API_V2_CONTAINER:-hetu-api-v2}"
COLLECTOR_V2_CONTAINER="${COLLECTOR_V2_CONTAINER:-hetu-collector-v2}"
BACKUP_TMP_DIR="${BACKUP_TMP_DIR:-/tmp/hetu-backup}"

mkdir -p "$BACKUP_TMP_DIR"

log() {
  echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*"
}

oss_cp() {
  "$OSSUTIL_BIN" -c "$OSSUTIL_CONFIG" -e "$BACKUP_OSS_ENDPOINT" cp -f "$1" "$2"
}

download_pg_backup() {
  local key="$1"
  local tier="$2"
  local db="$3"
  local work_dir="$4"
  local oss_prefix="oss://${BACKUP_OSS_BUCKET}/postgres/${tier}/${key}"

  log "Downloading ${db}.dump and SHA256SUMS from ${oss_prefix}..."
  oss_cp "${oss_prefix}/${db}.dump" "${work_dir}/${db}.dump"
  oss_cp "${oss_prefix}/SHA256SUMS" "${work_dir}/SHA256SUMS"

  log "Verifying SHA256 checksum for ${db}.dump..."
  (
    cd "$work_dir"
    grep " ${db}.dump\$" SHA256SUMS | sha256sum -c -
  )
}

cmd_verify_pg() {
  local key="${1:?Missing backup date/month}"
  shift
  local tier="weekly"
  local db="hetu_v2"
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --tier) tier="$2"; shift 2 ;;
      --db) db="$2"; shift 2 ;;
      *) echo "Unknown arg: $1" >&2; usage ;;
    esac
  done

  CLEANUP_WORK_DIR="${BACKUP_TMP_DIR}/verify-pg-$$"
  CLEANUP_VERIFY_DB="${db}_restore_verify"
  mkdir -p "$CLEANUP_WORK_DIR"

  cleanup_verify() {
    if [[ -n "${CLEANUP_VERIFY_DB:-}" ]]; then
      docker exec "$PG_CONTAINER" psql -U "$PG_USER" -d postgres -c "DROP DATABASE IF EXISTS ${CLEANUP_VERIFY_DB};" >/dev/null 2>&1 || true
    fi
    if [[ -n "${CLEANUP_WORK_DIR:-}" ]]; then
      rm -rf "$CLEANUP_WORK_DIR"
    fi
  }
  trap cleanup_verify EXIT

  download_pg_backup "$key" "$tier" "$db" "$CLEANUP_WORK_DIR"

  log "Creating temporary verification database: ${CLEANUP_VERIFY_DB}"
  docker exec "$PG_CONTAINER" psql -U "$PG_USER" -d postgres -v ON_ERROR_STOP=1 \
    -c "DROP DATABASE IF EXISTS ${CLEANUP_VERIFY_DB};" \
    -c "CREATE DATABASE ${CLEANUP_VERIFY_DB} OWNER ${PG_USER};"

  log "Restoring ${db}.dump into ${CLEANUP_VERIFY_DB}..."
  docker exec -i "$PG_CONTAINER" pg_restore -U "$PG_USER" -d "$CLEANUP_VERIFY_DB" --no-owner --no-privileges \
    < "${CLEANUP_WORK_DIR}/${db}.dump"

  log "Analyzing restored tables..."
  docker exec "$PG_CONTAINER" psql -U "$PG_USER" -d "$CLEANUP_VERIFY_DB" -c "ANALYZE;" >/dev/null
  docker exec "$PG_CONTAINER" psql -U "$PG_USER" -d "$CLEANUP_VERIFY_DB" -c "
    SELECT schemaname, relname AS table_name, n_live_tup AS approx_rows
    FROM pg_stat_user_tables
    ORDER BY n_live_tup DESC, relname ASC
    LIMIT 20;
  "

  if [[ "$db" == "hetu_v2" ]]; then
    log "Checking Alembic migration revision..."
    docker exec "$PG_CONTAINER" psql -U "$PG_USER" -d "$CLEANUP_VERIFY_DB" -c "SELECT version_num FROM alembic_version_v2;" || true
  fi

  log "=== Verification PASSED for ${db} (${tier}/${key}). Cleaning up temporary DB. ==="
}

cmd_restore_pg() {
  local key="${1:?Missing backup date/month}"
  local db="${2:?Missing target db (hetu_v2 or hetu)}"
  shift 2
  local tier="weekly"
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --tier) tier="$2"; shift 2 ;;
      *) echo "Unknown arg: $1" >&2; usage ;;
    esac
  done

  if [[ "$db" != "hetu_v2" && "$db" != "hetu" ]]; then
    echo "[ERROR] Target database must be 'hetu_v2' or 'hetu'." >&2
    exit 2
  fi

  echo "============================================================"
  echo "警告：即将覆盖生产数据库 '${db}'！"
  echo "备份来源：oss://${BACKUP_OSS_BUCKET}/postgres/${tier}/${key}/${db}.dump"
  echo "============================================================"
  read -r -p "请输入 RESTORE-${db} 确认继续: " confirm
  if [[ "$confirm" != "RESTORE-${db}" ]]; then
    echo "已取消恢复操作。"
    exit 1
  fi

  CLEANUP_RESTORE_DIR="${BACKUP_TMP_DIR}/restore-pg-$$"
  mkdir -p "$CLEANUP_RESTORE_DIR"
  trap 'rm -rf "${CLEANUP_RESTORE_DIR:-}"' EXIT

  # 1. 下载并校验目标备份
  download_pg_backup "$key" "$tier" "$db" "$CLEANUP_RESTORE_DIR"

  # 2. 恢复前先对当前线上库做一份兜底快照
  local emergency_dump="${BACKUP_TMP_DIR}/pre_restore_${db}_$(date +%Y%m%d_%H%M%S).dump"
  log "Taking pre-restore safety dump to ${emergency_dump}..."
  docker exec "$PG_CONTAINER" pg_dump -U "$PG_USER" -Fc -Z 6 "$db" > "$emergency_dump"

  # 3. 停止写入该库的业务容器
  local stopped_containers=()
  if [[ "$db" == "hetu_v2" ]]; then
    stopped_containers=("$API_V2_CONTAINER" "$COLLECTOR_V2_CONTAINER")
  else
    stopped_containers=("hetu-backend-api-1")
  fi

  log "Stopping containers: ${stopped_containers[*]}..."
  docker stop "${stopped_containers[@]}"

  # 4. 断开残留连接、重建数据库并恢复
  log "Terminating active sessions and recreating database ${db}..."
  docker exec "$PG_CONTAINER" psql -U "$PG_USER" -d postgres -v ON_ERROR_STOP=1 \
    -c "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = '${db}' AND pid <> pg_backend_pid();" \
    -c "DROP DATABASE IF EXISTS ${db};" \
    -c "CREATE DATABASE ${db} OWNER ${PG_USER};"

  log "Restoring ${db}.dump into ${db}..."
  docker exec -i "$PG_CONTAINER" pg_restore -U "$PG_USER" -d "$db" --no-owner --no-privileges \
    < "${CLEANUP_RESTORE_DIR}/${db}.dump"

  # 5. 重新启动业务容器并做基础健康检查
  log "Starting containers: ${stopped_containers[*]}..."
  docker start "${stopped_containers[@]}"

  if [[ "$db" == "hetu_v2" ]]; then
    log "Waiting for hetu-api-v2 health check..."
    sleep 5
    curl -fsS http://127.0.0.1:8001/api/v2/capabilities >/dev/null && \
      log "hetu-api-v2 /api/v2/capabilities OK!" || \
      log "[WARN] hetu-api-v2 health check did not pass immediately, please check docker logs hetu-api-v2"
  fi

  log "=== Database '${db}' restored successfully! Safety dump kept at: ${emergency_dump} ==="
}

cmd_restore_prom() {
  local target_dir="/tmp/hetu-prom-restore"
  local months=()
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --target-dir) target_dir="$2"; shift 2 ;;
      *) months+=("$1"); shift ;;
    esac
  done

  if [[ ${#months[@]} -eq 0 ]]; then
    echo "[ERROR] Please specify at least one month (YYYY-MM)." >&2
    usage
  fi

  mkdir -p "$target_dir"
  CLEANUP_PROM_WORK_DIR="${BACKUP_TMP_DIR}/restore-prom-$$"
  mkdir -p "$CLEANUP_PROM_WORK_DIR"
  trap 'rm -rf "${CLEANUP_PROM_WORK_DIR:-}"' EXIT

  for ym in "${months[@]}"; do
    if [[ ! "$ym" =~ ^[0-9]{4}-[0-9]{2}$ ]]; then
      echo "[ERROR] Invalid month format (expected YYYY-MM): $ym" >&2
      exit 2
    fi
    local year="${ym%-*}"
    local archive="prometheus-${ym}.tar.gz"
    local oss_prefix="oss://${BACKUP_OSS_BUCKET}/prometheus/monthly/${year}"

    log "Downloading ${archive} and checksum from ${oss_prefix}..."
    oss_cp "${oss_prefix}/${archive}" "${CLEANUP_PROM_WORK_DIR}/${archive}"
    oss_cp "${oss_prefix}/${archive}.sha256" "${CLEANUP_PROM_WORK_DIR}/${archive}.sha256"
    oss_cp "${oss_prefix}/prometheus-${ym}.manifest.json" "${target_dir}/prometheus-${ym}.manifest.json" || true

    log "Verifying SHA256 for ${archive}..."
    (
      cd "$CLEANUP_PROM_WORK_DIR"
      sha256sum -c "${archive}.sha256"
    )

    log "Extracting ${archive} into ${target_dir}..."
    tar -xzf "${CLEANUP_PROM_WORK_DIR}/${archive}" -C "$target_dir"
    rm -f "${CLEANUP_PROM_WORK_DIR}/${archive}" "${CLEANUP_PROM_WORK_DIR}/${archive}.sha256"
  done

  cat <<EOF

============================================================
Prometheus 历史数据已解压并校验完成：${target_dir}
============================================================
[方式 1 - 推荐] 启动独立临时 Prometheus 实例只读查询（不影响线上、不受 365d 过期清理影响）：
  docker run --rm -d --name hetu-prom-archive-view \\
    -p 127.0.0.1:9099:9090 \\
    -v "${target_dir}:/prometheus/data:ro" \\
    quay.io/prometheus/prometheus:v2.45.0 \\
    --storage.tsdb.path=/prometheus/data \\
    --storage.tsdb.retention.time=10y

  # 查看完毕后关闭并清理：
  docker stop hetu-prom-archive-view && rm -rf "${target_dir}"

[方式 2 - 灾难重建] 合入线上 Prometheus 数据卷（⚠️ 注意：超过 365 天的老块启动时会被线上 retention=365d 自动清理）：
  1. docker stop hetu-backend-prometheus-1
  2. sudo cp -rn "${target_dir}/01"* /var/lib/docker/volumes/hetu-backend_prometheus_data/_data/data/
  3. sudo chown -R 65534:65534 /var/lib/docker/volumes/hetu-backend_prometheus_data/_data/data/
  4. docker start hetu-backend-prometheus-1
EOF
}

SUBCMD="$1"
shift
case "$SUBCMD" in
  verify-pg)    cmd_verify_pg "$@" ;;
  restore-pg)   cmd_restore_pg "$@" ;;
  restore-prom) cmd_restore_prom "$@" ;;
  *)            usage ;;
esac
