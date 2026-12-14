#!/usr/bin/env bash
# Hetu V2 (+ 共存 V1) 每周 PostgreSQL 全量 & 核心配置备份至阿里云 OSS（内网免流）
#
# 用法：
#   ./backup_postgres_weekly.sh [--env /home/hetu/hetu_backend_v2/.env.backup]
#
# 建议 Crontab（每周日凌晨 03:00 执行）：
#   0 3 * * 0 /home/hetu/hetu_backend_v2/scripts/backup/backup_postgres_weekly.sh >> /home/hetu/hetu_backend_v2/logs/backup_postgres.log 2>&1

set -euo pipefail

ENV_FILE="${BACKUP_ENV_FILE:-/home/hetu/hetu_backend_v2/.env.backup}"
while [[ $# -gt 0 ]]; do
  case "$1" in
    --env)
      ENV_FILE="$2"
      shift 2
      ;;
    *)
      echo "Unknown argument: $1" >&2
      exit 2
      ;;
  esac
done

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
PROM_CONTAINER="${PROM_CONTAINER:-hetu-backend-prometheus-1}"
PUSHGATEWAY_URL="${PUSHGATEWAY_URL:-http://hetu-backend-pushgateway-1:9091}"
BACKUP_TMP_DIR="${BACKUP_TMP_DIR:-/tmp/hetu-backup}"
BACKUP_LOCAL_LATEST_DIR="${BACKUP_LOCAL_LATEST_DIR:-/home/hetu/hetu_backup_latest}"
BACKUP_LOG_DIR="${BACKUP_LOG_DIR:-/home/hetu/hetu_backend_v2/logs}"

mkdir -p "$BACKUP_TMP_DIR" "$BACKUP_LOCAL_LATEST_DIR" "$BACKUP_LOG_DIR"

LOCK_FILE="/tmp/hetu_backup_postgres.lock"
exec 9>"$LOCK_FILE"
if ! flock -n 9; then
  echo "[WARN] Another postgres backup is already running, exiting."
  exit 0
fi

START_TS="$(date +%s)"
DATE_STR="$(date +%Y-%m-%d)"
WORK_DIR="${BACKUP_TMP_DIR}/pg-${DATE_STR}-$$"
mkdir -p "$WORK_DIR"

EXIT_CODE=1
TOTAL_BYTES=0

push_metrics() {
  local end_ts duration success_val
  end_ts="$(date +%s)"
  duration=$((end_ts - START_TS))
  success_val=0
  if [[ "$EXIT_CODE" -eq 0 ]]; then
    success_val=1
  fi
  local payload
  payload=$(cat <<EOF
# TYPE hetu_backup_success gauge
hetu_backup_success{job_type="postgres_weekly"} ${success_val}
# TYPE hetu_backup_last_run_timestamp_seconds gauge
hetu_backup_last_run_timestamp_seconds{job_type="postgres_weekly"} ${end_ts}
# TYPE hetu_backup_duration_seconds gauge
hetu_backup_duration_seconds{job_type="postgres_weekly"} ${duration}
# TYPE hetu_backup_size_bytes gauge
hetu_backup_size_bytes{job_type="postgres_weekly"} ${TOTAL_BYTES}
EOF
)
  if [[ "$EXIT_CODE" -eq 0 ]]; then
    payload="${payload}"$'\n'"# TYPE hetu_backup_last_success_timestamp_seconds gauge"$'\n'"hetu_backup_last_success_timestamp_seconds{job_type=\"postgres_weekly\"} ${end_ts}"
  fi
  # 通过已接入 backend 网络的容器推送给 Pushgateway，推送失败不影响主流程
  docker exec -i "$PROM_CONTAINER" sh -c \
    "wget -qO- --post-data=\"\$(cat)\" \"${PUSHGATEWAY_URL}/metrics/job/hetu_backup/instance/postgres_weekly\" >/dev/null 2>&1" \
    <<<"$payload" || true
}

cleanup() {
  rm -rf "$WORK_DIR"
  push_metrics
}
trap cleanup EXIT

log() {
  echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*"
}

oss_cp() {
  local src="$1"
  local dst="$2"
  "$OSSUTIL_BIN" -c "$OSSUTIL_CONFIG" -e "$BACKUP_OSS_ENDPOINT" cp -f "$src" "$dst"
}

log "=== Start weekly PostgreSQL & configs backup (${DATE_STR}) ==="

# 1. 备份全局角色/权限
log "Dumping PostgreSQL globals..."
docker exec "$PG_CONTAINER" pg_dumpall -U "$PG_USER" --globals-only > "${WORK_DIR}/globals.sql"

# 2. 备份 hetu_v2 与 hetu（custom 压缩格式，支持按表恢复）
for db in hetu_v2 hetu; do
  log "Dumping database: ${db}..."
  docker exec "$PG_CONTAINER" pg_dump -U "$PG_USER" -Fc -Z 6 "$db" > "${WORK_DIR}/${db}.dump"
done

# 3. 打包核心基础设施配置（不包含明文 .env.v2，密钥由 GitHub Secrets 托管）
log "Archiving core infrastructure configs..."
CONFIG_FILES=()
for p in \
  /home/hetu/hetu_backend_v2/docker-compose.coexist.yml \
  /home/hetu/hetu_frontend/nginx.conf \
  /opt/hetu-backend/deploy/prometheus/prometheus.yml \
  /opt/hetu-backend/deploy/prometheus/include
do
  if [[ -e "$p" ]]; then
    CONFIG_FILES+=("$p")
  fi
done
if [[ ${#CONFIG_FILES[@]} -gt 0 ]]; then
  tar -czf "${WORK_DIR}/configs-${DATE_STR}.tar.gz" "${CONFIG_FILES[@]}" 2>/dev/null || \
    tar -czf "${WORK_DIR}/configs-${DATE_STR}.tar.gz" --ignore-failed-read "${CONFIG_FILES[@]}"
fi

# 4. 生成 SHA256 校验清单
(
  cd "$WORK_DIR"
  sha256sum globals.sql hetu_v2.dump hetu.dump configs-*.tar.gz > SHA256SUMS
)

TOTAL_BYTES="$(du -sb "$WORK_DIR" | awk '{print $1}')"
log "Backup files prepared (total ${TOTAL_BYTES} bytes). Uploading to OSS..."

# 5. 上传至 OSS（每周目录 + 每月首周额外写入 monthly 长期归档目录）
OSS_WEEKLY_PREFIX="oss://${BACKUP_OSS_BUCKET}/postgres/weekly/${DATE_STR}"
for f in globals.sql hetu_v2.dump hetu.dump SHA256SUMS; do
  oss_cp "${WORK_DIR}/${f}" "${OSS_WEEKLY_PREFIX}/${f}"
done

if [[ -f "${WORK_DIR}/configs-${DATE_STR}.tar.gz" ]]; then
  oss_cp "${WORK_DIR}/configs-${DATE_STR}.tar.gz" \
    "oss://${BACKUP_OSS_BUCKET}/configs/weekly/${DATE_STR}/configs-${DATE_STR}.tar.gz"
fi

# 每月 1~7 日（即每月第一个周日）顺带写入 monthly 目录供长期保留
DAY_OF_MONTH="$(date +%d)"
if (( 10#$DAY_OF_MONTH <= 7 )); then
  MONTH_STR="$(date +%Y-%m)"
  OSS_MONTHLY_PREFIX="oss://${BACKUP_OSS_BUCKET}/postgres/monthly/${MONTH_STR}"
  log "First week of month detected, archiving monthly copy to ${OSS_MONTHLY_PREFIX}..."
  for f in globals.sql hetu_v2.dump hetu.dump SHA256SUMS; do
    oss_cp "${WORK_DIR}/${f}" "${OSS_MONTHLY_PREFIX}/${f}"
  done
fi

# 6. 本地仅覆盖保留最新 1 份应急（约 5MB），避免磁盘膨胀
cp -f "${WORK_DIR}/hetu_v2.dump" "${BACKUP_LOCAL_LATEST_DIR}/hetu_v2.latest.dump"
cp -f "${WORK_DIR}/hetu.dump" "${BACKUP_LOCAL_LATEST_DIR}/hetu.latest.dump"
cp -f "${WORK_DIR}/globals.sql" "${BACKUP_LOCAL_LATEST_DIR}/globals.latest.sql"
cp -f "${WORK_DIR}/SHA256SUMS" "${BACKUP_LOCAL_LATEST_DIR}/SHA256SUMS"
echo "${DATE_STR}" > "${BACKUP_LOCAL_LATEST_DIR}/BACKUP_DATE"

EXIT_CODE=0
log "=== Weekly PostgreSQL & configs backup succeeded (${OSS_WEEKLY_PREFIX}) ==="
