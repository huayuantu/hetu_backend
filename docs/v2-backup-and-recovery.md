# Hetu SCADA V2 备份体系与灾难恢复手册

> 本文档定义 Hetu V2（及共存 V1 PostgreSQL / Prometheus）生产环境的自动化 OSS 备份机制、阿里云配置规范与完备的灾难恢复计划（DRP）。

---

## 1. 设计目标与策略总览

- **生产主机**：阿里云 ECS 成都（`cn-chengdu`），40GB 磁盘（剩余约 15GB），**本地不囤积历史备份**。
- **备份目标**：阿里云 OSS **成都同地域独立私有 Bucket**（如 `hetu-scada-backup`），通过内网 Endpoint `oss-cn-chengdu-internal.aliyuncs.com` 传输，**上传与恢复下载均 0 公网流量费**。
- **隔离范围**：仅覆盖 Hetu 业务（`hetu_v2`、`hetu`、Prometheus TSDB、核心配置），不包含同机 `heshop` 服务。

| 备份对象 | 频率 & 触发时间 | RPO（最大数据丢失） | RTO（目标恢复时长） | 备份方式 | OSS 保留策略（Lifecycle） |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **PostgreSQL** (`hetu_v2` + `hetu` + `globals`) | **每周日 03:00** | ≤ 7 天 | ≤ 15 分钟 | `pg_dump -Fc` 全量压缩 + `SHA256SUMS` | `postgres/weekly/` 保留 **90 天**；每月首周同步写入 `postgres/monthly/` 保留 **365 天**（低频存储） |
| **核心基础设施配置**（`nginx.conf`、`prometheus.yml`、`docker-compose.coexist.yml`） | **每周日 03:00** | ≤ 7 天 | ≤ 10 分钟 | `tar.gz` 随周备打包（`.env.v2` 密钥由 GitHub Secrets 托管，不以明文进 OSS） | `configs/weekly/` 保留 **90 天** |
| **Prometheus TSDB 历史曲线** | **每月 1 日 04:00** | 备份上个自然月（线上本地保留 365 天 / 6GB 上限滚动数据） | 临时查询 ≤ 5 分钟；全量合入 ≤ 20 分钟 | Admin API 热快照 → 筛选与上月有时间交集的全部 Block → 按月打包 `prometheus-YYYY-MM.tar.gz` + `manifest.json` + `sha256` | `prometheus/monthly/` **长期保留**（30 天后转低频访问 IA，180 天后可转归档存储） |
| **Redis** | 不单独备份 | — | 秒级重建 | 实时点位缓存与会话，由 `hetu-collector-v2` 重建 | — |

### OSS 目录结构规范

```text
oss://hetu-scada-backup/
├── postgres/
│   ├── weekly/
│   │   └── 2026-12-20/
│   │       ├── hetu_v2.dump
│   │       ├── hetu.dump
│   │       ├── globals.sql
│   │       └── SHA256SUMS
│   └── monthly/
│       └── 2026-12/
│           ├── hetu_v2.dump
│           ├── hetu.dump
│           ├── globals.sql
│           └── SHA256SUMS
├── configs/
│   └── weekly/
│       └── 2026-12-20/
│           └── configs-2026-12-20.tar.gz
└── prometheus/
    └── monthly/
        └── 2026/
            ├── prometheus-2026-11.tar.gz
            ├── prometheus-2026-11.tar.gz.sha256
            └── prometheus-2026-11.manifest.json
```

---

## 2. 阿里云 OSS 与 RAM 一次性前置配置

### 2.1 创建独立私有 Bucket
1. 登录阿里云 OSS 控制台 → 创建 Bucket：
   - **名称**：`hetu-scada-backup`（若已被占用可改为 `hetu-scada-backup-xinhong` 等全局唯一名）
   - **地域**：**华西 1（成都 `cn-chengdu`）**（必须与 ECS 同地域以走内网免流）
   - **存储类型**：标准存储
   - **同城冗余**：建议开启 **同城冗余存储（ZRS）**，抵御单可用区机房故障
   - **读写权限**：**私有（Private）**，关闭公共访问
   - **服务端加密**：推荐开启 **OSS 完全托管（AES256）**

### 2.2 配置最小权限 RAM 子账号（防误删/防勒索）
新建 RAM 用户 `hetu-backup-bot`（仅开启 OpenAPI 调用访问），绑定自定义策略——**备份账号仅授予写入与读取校验权限，禁止删除历史备份**：

```json
{
  "Version": "1",
  "Statement": [
    {
      "Effect": "Allow",
      "Action": [
        "oss:PutObject",
        "oss:AbortMultipartUpload",
        "oss:ListMultipartUploads",
        "oss:ListParts",
        "oss:GetObject",
        "oss:HeadObject"
      ],
      "Resource": "acs:oss:*:*:hetu-scada-backup/*"
    },
    {
      "Effect": "Allow",
      "Action": [
        "oss:ListObjects"
      ],
      "Resource": "acs:oss:*:*:hetu-scada-backup"
    }
  ]
}
```

> **安全说明**：因为不授予 `oss:DeleteObject`，即便生产服务器被入侵，攻击者也无法删除 OSS 上的历史备份；过期清理完全由下方 OSS Lifecycle 规则自动完成。

### 2.3 配置 OSS 生命周期规则（Lifecycle）
在 Bucket 控制台 →「数据管理 → 生命周期」中新增以下 4 条规则：

| 规则名称 | 匹配前缀 | 存储沉降策略 | 自动过期删除 |
| :--- | :--- | :--- | :--- |
| `pg-weekly-expire` | `postgres/weekly/` | — | 90 天后删除 |
| `pg-monthly-archive` | `postgres/monthly/` | 30 天转低频访问（IA） | 365 天后删除 |
| `configs-weekly-expire` | `configs/weekly/` | — | 90 天后删除 |
| `prom-monthly-tier` | `prometheus/monthly/` | 30 天转低频访问（IA），180 天转归档存储 | 永久保留（或按需设 3 年） |

---

## 3. 生产服务器部署与初始化

### 3.1 安装单二进制 `ossutil` v2
```bash
ssh hetu@47.108.239.145
mkdir -p ~/.local/bin
curl -fsSL https://gosspublic.alicdn.com/ossutil/v2/2.4.1/ossutil-2.4.1-linux-amd64.zip -o /tmp/ossutil.zip
python3 -c 'import zipfile; zipfile.ZipFile("/tmp/ossutil.zip").extractall("/tmp/ossutil_extract")'
install -m 755 /tmp/ossutil_extract/ossutil-2.4.1-linux-amd64/ossutil ~/.local/bin/ossutil
rm -rf /tmp/ossutil.zip /tmp/ossutil_extract
~/.local/bin/ossutil version
```

### 3.2 配置 `ossutil` 凭据与 `.env.backup`
```bash
# 1. 写入 ossutil 凭据（替换为 RAM 子账号 AK/SK）
cat > ~/.ossutilconfig <<'EOF'
[default]
accessKeyID=<RAM_ACCESS_KEY_ID>
accessKeySecret=<RAM_ACCESS_KEY_SECRET>
region=cn-chengdu
endpoint=oss-cn-chengdu-internal.aliyuncs.com
EOF
chmod 600 ~/.ossutilconfig

# 2. 验证成都内网连通性
ossutil -c ~/.ossutilconfig ls oss://hetu-scada-backup/

# 3. 同步脚本与配置文件到 ~/hetu_backend_v2/scripts/backup/
mkdir -p ~/hetu_backend_v2/scripts/backup ~/hetu_backend_v2/logs
cp ~/hetu_backend_v2/scripts/backup/backup.env.example ~/hetu_backend_v2/.env.backup
chmod 600 ~/hetu_backend_v2/.env.backup
chmod +x ~/hetu_backend_v2/scripts/backup/*.sh
```

### 3.3 配置 Crontab 定时任务
执行 `crontab -e` 追加以下两行：

```cron
# 每周日 03:00 执行 PostgreSQL 全量 + 核心配置备份
0 3 * * 0 /home/hetu/hetu_backend_v2/scripts/backup/backup_postgres_weekly.sh >> /home/hetu/hetu_backend_v2/logs/backup_postgres.log 2>&1

# 每月 1 日 04:00 打包归档上个月 Prometheus TSDB 数据
0 4 1 * * /home/hetu/hetu_backend_v2/scripts/backup/backup_prometheus_monthly.sh >> /home/hetu/hetu_backend_v2/logs/backup_prometheus.log 2>&1
```

### 3.4 首次上线立即执行的初始化动作
1. **立即跑一次 PostgreSQL 周备验证**：
   ```bash
   ~/hetu_backend_v2/scripts/backup/backup_postgres_weekly.sh
   ```
2. **回溯归档当前线上的 6 个月 Prometheus 历史数据**（当前线上已存 2026-06 至 2026-11，6 月数据接近 180 天滚动淘汰窗口，建议第一时间补齐归档）：
   ```bash
   for m in 2026-06 2026-07 2026-08 2026-09 2026-10 2026-11; do
     ~/hetu_backend_v2/scripts/backup/backup_prometheus_monthly.sh --month "$m"
   done
   ```
3. **立即执行一次零风险恢复演练**：
   ```bash
   ~/hetu_backend_v2/scripts/backup/restore_verify.sh verify-pg "$(date +%Y-%m-%d)"
   ```

---

## 4. 备份监控与告警

两个备份脚本执行结束时都会自动向线上 `hetu-backend-pushgateway-1:9091` 推送以下指标：
- `hetu_backup_success{job_type="postgres_weekly|prometheus_monthly"}`（`1` 成功 / `0` 失败）
- `hetu_backup_last_success_timestamp_seconds{job_type=...}`
- `hetu_backup_duration_seconds{job_type=...}`
- `hetu_backup_size_bytes{job_type=...}`

建议在 Prometheus 告警规则中增加两条规则：
- **周备超时/失败**：`time() - hetu_backup_last_success_timestamp_seconds{job_type="postgres_weekly"} > 8 * 86400` 或 `hetu_backup_success{job_type="postgres_weekly"} == 0`
- **月备超时/失败**：`time() - hetu_backup_last_success_timestamp_seconds{job_type="prometheus_monthly"} > 33 * 86400` 或 `hetu_backup_success{job_type="prometheus_monthly"} == 0`

---

## 5. 完备的灾难恢复计划（Recovery Plan）

> **核心原则**：
> 1. 恢复前先校验 `SHA256`；
> 2. 任何生产写覆盖前，先对现状做一份兜底快照；
> 3. **严禁重启已停用的 V1 老采集器 `hetu-backend-collector-1`**。

### 场景 1：定期/上线前零风险恢复演练（推荐每季度执行 1 次）

在不触碰线上库的前提下，从 OSS 拉取最新周备恢复到临时库 `hetu_v2_restore_verify`，校验表行数与 Alembic 版本后自动清理：

```bash
# 查看 OSS 现有周备日期列表
ossutil -c ~/.ossutilconfig ls -d oss://hetu-scada-backup/postgres/weekly/

# 执行零风险演练
~/hetu_backend_v2/scripts/backup/restore_verify.sh verify-pg 2026-12-20
```

验收标准：
- `SHA256` 校验 `OK`；
- `pg_restore` 无致命错误；
- 核心业务表（站点、设备、点位、用户、报警等）行数符合预期；
- `alembic_version_v2` 有有效版本号。

---

### 场景 2：单表误删 / 局部数据误修改恢复（零停机）

不覆盖整库，先将备份恢复到临时库，再精准提取受影响表或记录回写线上：

```bash
# 1. 下载目标周备并恢复到临时库 hetu_v2_temp
ossutil -c ~/.ossutilconfig cp oss://hetu-scada-backup/postgres/weekly/2026-12-20/hetu_v2.dump /tmp/hetu_v2.dump
docker exec hetu-backend-postgres-1 psql -U hetu -d postgres -c "CREATE DATABASE hetu_v2_temp OWNER hetu;"
docker exec -i hetu-backend-postgres-1 pg_restore -U hetu -d hetu_v2_temp --no-owner --no-privileges < /tmp/hetu_v2.dump

# 2. 导出单表数据（示例：仅导出指定表 data）
docker exec hetu-backend-postgres-1 pg_dump -U hetu -d hetu_v2_temp -t <table_name> --data-only --inserts > /tmp/table_patch.sql

# 3. 人工审阅 /tmp/table_patch.sql 后再按需回写 hetu_v2，最后清理临时库与文件
docker exec hetu-backend-postgres-1 psql -U hetu -d postgres -c "DROP DATABASE hetu_v2_temp;"
rm -f /tmp/hetu_v2.dump /tmp/table_patch.sql
```

---

### 场景 3：PostgreSQL 全库灾难恢复（数据库损坏 / 误删库）

直接使用内置恢复脚本（自动完成：交互确认 → 下载并校验 SHA256 → 对现库做兜底 dump → 停止写入容器 → 重建库与 `pg_restore` → 重启容器 → 健康检查）：

```bash
# 恢复 V2 主库（从周备）
~/hetu_backend_v2/scripts/backup/restore_verify.sh restore-pg 2026-12-20 hetu_v2

# 若需从月度长期归档恢复
~/hetu_backend_v2/scripts/backup/restore_verify.sh restore-pg 2026-12 hetu_v2 --tier monthly

# 若同时需要恢复 V1 共存库
~/hetu_backend_v2/scripts/backup/restore_verify.sh restore-pg 2026-12-20 hetu
```

**恢复后必检清单**：
1. 若代码版本高于备份时的数据库 Schema，检查并执行 Alembic 迁移：
   ```bash
   docker exec hetu-api-v2 /app/.venv/bin/alembic current
   # 如落后于代码版本，确认后执行：
   docker exec hetu-api-v2 /app/.venv/bin/alembic upgrade head
   ```
2. 验证 V2 核心接口与采集器：
   ```bash
   curl -fsS http://127.0.0.1:8001/api/v2/capabilities
   docker exec hetu-collector-v2 /app/.venv/bin/python -c "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:9108/health').read().decode())"
   ```
3. 登录桌面端抽查总览、组态、点位实时值、历史曲线与视频通道。
4. 确认线上稳定运行 24 小时后，删除 `/tmp/hetu-backup/pre_restore_*.dump` 释放空间。

---

### 场景 4：Prometheus 按月 / 跨多月历史曲线恢复

> **⚠️ 重要红线**：线上 Prometheus 配置了 `--storage.tsdb.retention.time=365d --storage.tsdb.retention.size=6GB`。如果把 **超过 365 天** 的历史月包直接拷进线上卷并启动，Prometheus 会立刻按 retention 规则自动删除这些老块！因此请严格区分以下两种用途：

#### 4.1 审计/补查超过 365 天的历史曲线（推荐：独立只读临时实例）
```bash
# 拉取并校验 2026-06 和 2026-07 两个月的数据到隔离目录
~/hetu_backend_v2/scripts/backup/restore_verify.sh restore-prom 2026-06 2026-07 --target-dir /tmp/hetu-prom-restore

# 启动独立临时只读 Prometheus（保留时间设 10y，不干扰线上服务）
docker run --rm -d --name hetu-prom-archive-view \
  -p 127.0.0.1:9099:9090 \
  -v /tmp/hetu-prom-restore:/prometheus/data:ro \
  quay.io/prometheus/prometheus:v2.45.0 \
  --storage.tsdb.path=/prometheus/data \
  --storage.tsdb.retention.time=10y
```
通过 SSH 端口转发 `ssh -L 9099:127.0.0.1:9099 hetu@47.108.239.145` 即可在本地浏览器 `http://127.0.0.1:9099` 自由查询历史曲线或通过 PromQL API 导出 CSV。用完后：
```bash
docker stop hetu-prom-archive-view && rm -rf /tmp/hetu-prom-restore
```

#### 4.2 线上 TSDB 损坏 / 灾备重建（合入近 365 天内的月包）
```bash
# 1. 拉取近 12 个月（按实际已归档月份）归档包到 /tmp/hetu-prom-restore
~/hetu_backend_v2/scripts/backup/restore_verify.sh restore-prom 2026-07 2026-08 2026-09 2026-10 2026-11 2026-12

# 2. 停 Prometheus，合入 block 目录并修正 nobody (65534) 属主
docker stop hetu-backend-prometheus-1
sudo cp -rn /tmp/hetu-prom-restore/01* /var/lib/docker/volumes/hetu-backend_prometheus_data/_data/data/
sudo chown -R 65534:65534 /var/lib/docker/volumes/hetu-backend_prometheus_data/_data/data/

# 3. 启动 Prometheus 并清理临时目录
docker start hetu-backend-prometheus-1
rm -rf /tmp/hetu-prom-restore
```
*(说明：跨月打包时相邻月份边界可能包含同一个 ULID 的 block，使用 `cp -rn` 会自动跳过重复 ULID，避免冲突。)*

---

### 场景 5：整台 ECS 彻底损毁 / 迁移新机（从零重建顺序）

若遇到机房/磁盘不可逆故障，按以下顺序在成都新建一台 ECS 即可在 30–60 分钟内恢复全部业务：

1. **基础环境**：安装 Docker、Docker Compose、`ossutil`（配置成都内网 `~/.ossutilconfig`）。
2. **下载最新配置包与数据库周备**：
   ```bash
   ossutil cp -r oss://hetu-scada-backup/configs/weekly/<LATEST_DATE>/ /tmp/restore-configs/
   ossutil cp -r oss://hetu-scada-backup/postgres/weekly/<LATEST_DATE>/ /tmp/restore-pg/
   ```
3. **拉起基础设施层**：先启动 PostgreSQL 14、Redis、Prometheus（v2.45.0，开启 `--web.enable-admin-api`、`--storage.tsdb.retention.time=365d` 和 `--storage.tsdb.retention.size=6GB`）、Pushgateway、Nginx，并还原 `/opt/hetu-backend/deploy/prometheus/` 和 `~/hetu_frontend/nginx.conf`。
4. **恢复数据库**：先导入 `globals.sql`，再创建并恢复 `hetu_v2.dump` 与 `hetu.dump`。
5. **恢复 Prometheus 历史曲线**：按场景 4.2 拉取近 6 个月的月包合入 `/prometheus/data/`。
6. **恢复 V2 服务与密钥**：在 GitHub Actions 页面手动触发 **`Build and Deploy V2`（`workflow_dispatch`）**（将 `DEPLOY_HOST` Secret 更新为新机 IP），自动渲染 `.env.v2` 并拉起 `hetu-api-v2` 与 `hetu-collector-v2`。
7. **切换 DNS 与 HTTPS 证书**：将 `app1.xinhong.tech` 解析指向新机 IP，重新签发或迁入 `acme.sh` 证书并 reload Nginx。
8. **配置新机 Crontab**：按第 3.3 节恢复周备与月备定时任务。
