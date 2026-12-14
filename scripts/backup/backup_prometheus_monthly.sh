#!/usr/bin/env bash
# Hetu Prometheus TSDB 按月归档备份至阿里云 OSS（内网免流）
#
# 功能：
#   默认在每月 1 日凌晨备份「上个月」的全部 Prometheus TSDB block（含跨月边界 block 以防断层），
#   打包为单文件 prometheus-YYYY-MM.tar.gz 并附带 manifest.json 与 sha256 上传至 OSS，
#   上传完成后立即删除容器内 snapshot 与本地临时文件，确保 40G 磁盘零残留。
#
# 用法：
#   ./backup_prometheus_monthly.sh                      # 自动备份上个月（东八区自然月）
#   ./backup_prometheus_monthly.sh --month 2026-06      # 指定月份回溯归档
#
# 建议 Crontab（每月 1 日凌晨 04:00 执行）：
#   0 4 1 * * /home/hetu/hetu_backend_v2/scripts/backup/backup_prometheus_monthly.sh >> /home/hetu/hetu_backend_v2/logs/backup_prometheus.log 2>&1

set -euo pipefail

ENV_FILE="${BACKUP_ENV_FILE:-/home/hetu/hetu_backend_v2/.env.backup}"
TARGET_MONTH=""

while [[ $# -gt 0 ]]; do
  case "$1" in
    --env)
      ENV_FILE="$2"
      shift 2
      ;;
    --month)
      TARGET_MONTH="$2"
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
PROM_CONTAINER="${PROM_CONTAINER:-hetu-backend-prometheus-1}"
PUSHGATEWAY_URL="${PUSHGATEWAY_URL:-http://hetu-backend-pushgateway-1:9091}"
BACKUP_TMP_DIR="${BACKUP_TMP_DIR:-/tmp/hetu-backup}"
BACKUP_LOG_DIR="${BACKUP_LOG_DIR:-/home/hetu/hetu_backend_v2/logs}"

mkdir -p "$BACKUP_TMP_DIR" "$BACKUP_LOG_DIR"

LOCK_FILE="/tmp/hetu_backup_prometheus.lock"
exec 9>"$LOCK_FILE"
if ! flock -n 9; then
  echo "[WARN] Another prometheus backup is already running, exiting."
  exit 0
fi

# 计算目标月份（默认上个月，基于东八区 Asia/Shanghai）
if [[ -z "$TARGET_MONTH" ]]; then
  TARGET_MONTH="$(python3 -c '
import datetime
tz = datetime.timezone(datetime.timedelta(hours=8))
now = datetime.datetime.now(tz)
first = now.replace(day=1)
prev = first - datetime.timedelta(days=1)
print(prev.strftime("%Y-%m"))
')"
fi

if [[ ! "$TARGET_MONTH" =~ ^[0-9]{4}-[0-9]{2}$ ]]; then
  echo "[ERROR] Invalid --month format (expected YYYY-MM): $TARGET_MONTH" >&2
  exit 2
fi

TARGET_YEAR="${TARGET_MONTH%-*}"
START_TS="$(date +%s)"
WORK_DIR="${BACKUP_TMP_DIR}/prom-${TARGET_MONTH}-$$"
mkdir -p "$WORK_DIR"

SNAP_NAME=""
EXIT_CODE=1
ARCHIVE_BYTES=0

log() {
  echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*"
}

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
hetu_backup_success{job_type="prometheus_monthly"} ${success_val}
# TYPE hetu_backup_last_run_timestamp_seconds gauge
hetu_backup_last_run_timestamp_seconds{job_type="prometheus_monthly"} ${end_ts}
# TYPE hetu_backup_duration_seconds gauge
hetu_backup_duration_seconds{job_type="prometheus_monthly"} ${duration}
# TYPE hetu_backup_size_bytes gauge
hetu_backup_size_bytes{job_type="prometheus_monthly"} ${ARCHIVE_BYTES}
EOF
)
  if [[ "$EXIT_CODE" -eq 0 ]]; then
    payload="${payload}"$'\n'"# TYPE hetu_backup_last_success_timestamp_seconds gauge"$'\n'"hetu_backup_last_success_timestamp_seconds{job_type=\"prometheus_monthly\"} ${end_ts}"
  fi
  docker exec -i "$PROM_CONTAINER" sh -c \
    "wget -qO- --post-data=\"\$(cat)\" \"${PUSHGATEWAY_URL}/metrics/job/hetu_backup/instance/prometheus_monthly\" >/dev/null 2>&1" \
    <<<"$payload" || true
}

cleanup() {
  if [[ -n "$SNAP_NAME" ]]; then
    log "Cleaning up Prometheus snapshot: ${SNAP_NAME}"
    docker exec "$PROM_CONTAINER" rm -rf "/prometheus/data/snapshots/${SNAP_NAME}" || true
  fi
  rm -rf "$WORK_DIR"
  push_metrics
}
trap cleanup EXIT

oss_cp() {
  local src="$1"
  local dst="$2"
  "$OSSUTIL_BIN" -c "$OSSUTIL_CONFIG" -e "$BACKUP_OSS_ENDPOINT" cp -f "$src" "$dst"
}

log "=== Start monthly Prometheus TSDB backup for ${TARGET_MONTH} ==="

# 1. 通过 Admin API 创建一致性硬链接快照（几乎不占额外磁盘）
SNAP_RESP="$(docker exec "$PROM_CONTAINER" wget -qO- --post-data="" http://127.0.0.1:9090/api/v1/admin/tsdb/snapshot)"
SNAP_NAME="$(python3 -c '
import json, sys
data = json.loads(sys.argv[1])
if data.get("status") != "success":
    raise SystemExit(f"Snapshot failed: {data}")
print(data["data"]["name"])
' "$SNAP_RESP")"

SNAP_DIR="/prometheus/data/snapshots/${SNAP_NAME}"
log "Created Prometheus snapshot: ${SNAP_DIR}"

# 2. 读取快照内所有 block 的 meta.json，筛选与目标自然月 (+08:00) 有时间交集的全部 block
META_DUMP="${WORK_DIR}/meta_dump.txt"
docker exec "$PROM_CONTAINER" sh -c "
for f in ${SNAP_DIR}/*/meta.json; do
  [ -f \"\$f\" ] || continue
  echo '===META_SEP==='
  cat \"\$f\"
  echo ''
done
" > "$META_DUMP"

SELECTED_BLOCKS_FILE="${WORK_DIR}/selected_blocks.txt"
MANIFEST_FILE="${WORK_DIR}/prometheus-${TARGET_MONTH}.manifest.json"

python3 - "$TARGET_MONTH" "$META_DUMP" "$SELECTED_BLOCKS_FILE" "$MANIFEST_FILE" <<'PYEOF'
import datetime
import json
import sys

target_month, meta_dump_path, selected_path, manifest_path = sys.argv[1:5]
year, month = map(int, target_month.split("-"))
tz = datetime.timezone(datetime.timedelta(hours=8))
start_dt = datetime.datetime(year, month, 1, 0, 0, 0, tzinfo=tz)
if month == 12:
    end_dt = datetime.datetime(year + 1, 1, 1, 0, 0, 0, tzinfo=tz)
else:
    end_dt = datetime.datetime(year, month + 1, 1, 0, 0, 0, tzinfo=tz)

start_ms = int(start_dt.timestamp() * 1000)
end_ms = int(end_dt.timestamp() * 1000)

with open(meta_dump_path, "r", encoding="utf-8") as fh:
    raw = fh.read()

selected = []
for chunk in raw.split("===META_SEP==="):
    chunk = chunk.strip()
    if not chunk:
        continue
    meta = json.loads(chunk)
    min_t = int(meta["minTime"])
    max_t = int(meta["maxTime"])
    # 只要 block 与目标月份有时间交集即纳入，防止月末/月初边界断层
    if max_t > start_ms and min_t < end_ms:
        selected.append({
            "ulid": meta["ulid"],
            "minTime": min_t,
            "maxTime": max_t,
            "minTimeIso": datetime.datetime.fromtimestamp(min_t / 1000, tz).isoformat(),
            "maxTimeIso": datetime.datetime.fromtimestamp(max_t / 1000, tz).isoformat(),
            "stats": meta.get("stats", {}),
        })

selected.sort(key=lambda b: b["minTime"])

with open(selected_path, "w", encoding="utf-8") as fh:
    for b in selected:
        fh.write(b["ulid"] + "\n")

manifest = {
    "month": target_month,
    "timezone": "+08:00",
    "windowStartIso": start_dt.isoformat(),
    "windowEndIso": end_dt.isoformat(),
    "createdAtIso": datetime.datetime.now(tz).isoformat(),
    "blockCount": len(selected),
    "blocks": selected,
}
with open(manifest_path, "w", encoding="utf-8") as fh:
    json.dump(manifest, fh, ensure_ascii=False, indent=2)

print(f"Selected {len(selected)} blocks for {target_month}")
PYEOF

BLOCK_LIST="$(tr '\n' ' ' < "$SELECTED_BLOCKS_FILE" | xargs)"
if [[ -z "$BLOCK_LIST" ]]; then
  log "[WARN] No TSDB blocks found overlapping ${TARGET_MONTH}. Skipping upload."
  EXIT_CODE=0
  exit 0
fi

# 3. 容器内流式打包所选 block 至宿主机临时压缩包，并计算 SHA256
ARCHIVE_NAME="prometheus-${TARGET_MONTH}.tar.gz"
ARCHIVE_PATH="${WORK_DIR}/${ARCHIVE_NAME}"
log "Archiving blocks (${BLOCK_LIST}) into ${ARCHIVE_NAME}..."
# shellcheck disable=SC2086
docker exec "$PROM_CONTAINER" tar -czf - -C "$SNAP_DIR" $BLOCK_LIST > "$ARCHIVE_PATH"

(
  cd "$WORK_DIR"
  sha256sum "$ARCHIVE_NAME" > "${ARCHIVE_NAME}.sha256"
)

ARCHIVE_BYTES="$(stat -c%s "$ARCHIVE_PATH")"
log "Archive ready: ${ARCHIVE_NAME} (${ARCHIVE_BYTES} bytes). Uploading to OSS..."

# 4. 上传至 OSS 按年/月目录
OSS_PREFIX="oss://${BACKUP_OSS_BUCKET}/prometheus/monthly/${TARGET_YEAR}"
oss_cp "$ARCHIVE_PATH" "${OSS_PREFIX}/${ARCHIVE_NAME}"
oss_cp "${ARCHIVE_PATH}.sha256" "${OSS_PREFIX}/${ARCHIVE_NAME}.sha256"
oss_cp "$MANIFEST_FILE" "${OSS_PREFIX}/prometheus-${TARGET_MONTH}.manifest.json"

EXIT_CODE=0
log "=== Monthly Prometheus TSDB backup succeeded (${OSS_PREFIX}/${ARCHIVE_NAME}) ==="
