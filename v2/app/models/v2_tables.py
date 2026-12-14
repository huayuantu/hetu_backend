from datetime import UTC, date, datetime

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


def _utcnow() -> datetime:
    return datetime.now(UTC)


class AuthPasskeyCredential(Base):
    __tablename__ = "auth_passkey_credential"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("sys_user.id"), index=True, nullable=False)
    credential_id: Mapped[bytes] = mapped_column(LargeBinary, unique=True, nullable=False)
    public_key: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    sign_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    device_name: Mapped[str] = mapped_column(String(128), default="Workstation")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class AuthRefreshSession(Base):
    __tablename__ = "auth_refresh_session"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("sys_user.id"), index=True, nullable=False)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    device_info: Mapped[str] = mapped_column(String(255), default="")
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


class ScadaCommandAudit(Base):
    __tablename__ = "scada_command_audit"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    command_id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    site_id: Mapped[int] = mapped_column(Integer, index=True, nullable=False)
    variable_id: Mapped[int] = mapped_column(Integer, index=True, nullable=False)
    operator_id: Mapped[int] = mapped_column(Integer, nullable=False)
    old_value: Mapped[float | None] = mapped_column(Float, nullable=True)
    target_value: Mapped[float] = mapped_column(Float, nullable=False)
    actual_value: Mapped[float | None] = mapped_column(Float, nullable=True)
    status: Mapped[str] = mapped_column(String(32), default="PENDING", nullable=False)
    error_msg: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class ScadaQueryPreset(Base):
    __tablename__ = "scada_query_preset"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    site_id: Mapped[int] = mapped_column(Integer, index=True, nullable=False)
    user_id: Mapped[int] = mapped_column(Integer, index=True, nullable=False)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    variable_ids: Mapped[list[int]] = mapped_column(JSON, nullable=False)
    time_range: Mapped[str] = mapped_column(String(32), default="24h")
    step: Mapped[str] = mapped_column(String(16), default="5m")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


class ScadaManualEntry(Base):
    """站点运行台账（类 Excel 电子表格单元格存储）"""

    __tablename__ = "scada_manual_entry"
    __table_args__ = (
        UniqueConstraint(
            "site_id", "variable_id", "entry_date", "shift", name="uq_manual_entry_cell"
        ),
        Index("ix_manual_entry_site_date", "site_id", "entry_date"),
        Index("ix_manual_entry_var_date", "variable_id", "entry_date"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    site_id: Mapped[int] = mapped_column(Integer, index=True, nullable=False)
    variable_id: Mapped[int] = mapped_column(
        ForeignKey("scada_variable.id", ondelete="CASCADE"), index=True, nullable=False
    )
    entry_date: Mapped[date] = mapped_column(Date, nullable=False)
    shift: Mapped[str] = mapped_column(String(16), default="daily", nullable=False)
    value: Mapped[float | None] = mapped_column(Float, nullable=True)
    text_value: Mapped[str] = mapped_column(Text, default="", nullable=False)
    operator_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


class ScadaManualEntryAudit(Base):
    """运行台账修改留痕（历史解锁修改与纠错审计）"""

    __tablename__ = "scada_manual_entry_audit"
    __table_args__ = (Index("ix_manual_audit_site_created", "site_id", "created_at"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    site_id: Mapped[int] = mapped_column(Integer, index=True, nullable=False)
    variable_id: Mapped[int] = mapped_column(Integer, index=True, nullable=False)
    entry_date: Mapped[date] = mapped_column(Date, nullable=False)
    shift: Mapped[str] = mapped_column(String(16), default="daily", nullable=False)
    old_value: Mapped[str] = mapped_column(String(255), default="", nullable=False)
    new_value: Mapped[str] = mapped_column(String(255), default="", nullable=False)
    reason: Mapped[str] = mapped_column(String(255), default="", nullable=False)
    operator_id: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


class AppRelease(Base):
    """客户端发布版本元数据"""

    __tablename__ = "app_release"
    __table_args__ = (
        UniqueConstraint(
            "version", "platform", "arch", "channel", name="uq_app_release_ver_plat_arch_ch"
        ),
        Index("ix_app_release_lookup", "platform", "arch", "channel", "is_active"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    version: Mapped[str] = mapped_column(String(50), index=True, nullable=False)
    channel: Mapped[str] = mapped_column(String(16), default="stable", nullable=False)
    platform: Mapped[str] = mapped_column(String(16), index=True, nullable=False)
    arch: Mapped[str] = mapped_column(String(16), default="x64", nullable=False)
    download_url: Mapped[str] = mapped_column(String(512), nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    file_size: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False)
    release_notes: Mapped[str] = mapped_column(Text, default="", nullable=False)
    min_version: Mapped[str | None] = mapped_column(String(50), nullable=True)
    force_update: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, index=True, nullable=False)
    published_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


class AppUpdateLog(Base):
    """客户端更新行为审计日志"""

    __tablename__ = "app_update_log"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    client_version: Mapped[str] = mapped_column(String(50), index=True, nullable=False)
    target_version: Mapped[str] = mapped_column(String(50), index=True, nullable=False)
    platform: Mapped[str] = mapped_column(String(16), nullable=False)
    arch: Mapped[str] = mapped_column(String(16), default="x64", nullable=False)
    status: Mapped[str] = mapped_column(String(20), index=True, nullable=False)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    client_ip: Mapped[str | None] = mapped_column(String(64), nullable=True)
    device_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, index=True
    )


class ScadaProcessGraph(Base):
    """新一代 SVG 工艺组态图页（独立新表，与旧 scada_graph 完全隔离）"""

    __tablename__ = "scada_process_graph"
    __table_args__ = (Index("ix_process_graph_site_order", "site_id", "order"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    site_id: Mapped[int] = mapped_column(Integer, index=True, nullable=False)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    schema_version: Mapped[str] = mapped_column(String(32), default="hetu-svg-v1", nullable=False)
    data: Mapped[str] = mapped_column(
        Text,
        default='{"schema":"hetu-svg-v1","containers":[],"devices":[],"pipes":[],"groups":[]}',
        nullable=False,
    )
    order: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    status: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    remark: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, onupdate=_utcnow
    )


class PortalDemoLead(Base):
    """官网门户（hetu.xinhong.tech）企业演示预约线索"""

    __tablename__ = "portal_demo_lead"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    org_name: Mapped[str] = mapped_column(String(128), nullable=False)
    contact: Mapped[str] = mapped_column(String(128), nullable=False)
    note: Mapped[str] = mapped_column(Text, default="", nullable=False)
    source_host: Mapped[str] = mapped_column(String(128), default="hetu.xinhong.tech", nullable=False)
    client_ip: Mapped[str | None] = mapped_column(String(64), nullable=True)
    user_agent: Mapped[str | None] = mapped_column(String(256), nullable=True)
    status: Mapped[str] = mapped_column(String(24), default="new", index=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, index=True, nullable=False
    )
