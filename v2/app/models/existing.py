from datetime import UTC, datetime
from typing import Any

from sqlalchemy import JSON, Boolean, DateTime, Float, ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


def _utcnow() -> datetime:
    return datetime.now(UTC)


class SysUser(Base):
    __tablename__ = "sys_user"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    username: Mapped[str] = mapped_column(String(255), unique=True, nullable=False)
    password: Mapped[str] = mapped_column(String(255), nullable=False)
    nickname: Mapped[str] = mapped_column(String(255), default="")
    mobile: Mapped[str | None] = mapped_column(String(20), nullable=True)
    email: Mapped[str | None] = mapped_column(String(254), nullable=True)
    status: Mapped[int] = mapped_column(Integer, default=1)
    dept_id: Mapped[int] = mapped_column(Integer, default=1)
    create_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


class ScadaSite(Base):
    __tablename__ = "scada_site"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(255), unique=True, nullable=False)
    contact: Mapped[str] = mapped_column(String(255), default="")
    mobile: Mapped[str] = mapped_column(String(255), default="")
    status: Mapped[int] = mapped_column(Integer, default=1)
    longitude: Mapped[float] = mapped_column(Float, default=114.305215)
    latitude: Mapped[float] = mapped_column(Float, default=30.592849)
    create_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    remark: Mapped[str | None] = mapped_column(String(255), nullable=True)


class ScadaModule(Base):
    __tablename__ = "scada_module"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(255), unique=True, nullable=False)
    module_number: Mapped[str] = mapped_column(String(255), unique=True, nullable=False)
    module_secret: Mapped[str] = mapped_column(String(255), nullable=False)
    module_url: Mapped[str] = mapped_column(String(255), nullable=False)
    protocol: Mapped[str] = mapped_column(String(32), default="grm")
    config: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    poll_interval_seconds: Mapped[int] = mapped_column(Integer, default=5)
    history_push_interval_seconds: Mapped[int] = mapped_column(Integer, default=60)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    site_id: Mapped[int | None] = mapped_column(ForeignKey("scada_site.id"), nullable=True)


class ScadaVariable(Base):
    __tablename__ = "scada_variable"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    type: Mapped[str] = mapped_column(String(255), nullable=False)
    group: Mapped[str] = mapped_column(String(255), default="")
    rw: Mapped[bool] = mapped_column(Boolean, default=False)
    pulse: Mapped[bool] = mapped_column(Boolean, default=False)
    local: Mapped[bool] = mapped_column(Boolean, default=False)
    details: Mapped[str] = mapped_column(String(255), default="")
    address: Mapped[str] = mapped_column(String(255), default="")
    meta: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    module_id: Mapped[int] = mapped_column(ForeignKey("scada_module.id"), nullable=False)


class ScadaGraph(Base):
    __tablename__ = "scada_graph"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(255), unique=True, nullable=False)
    status: Mapped[int] = mapped_column(Integer, default=1)
    data: Mapped[str] = mapped_column(Text, default="{}")
    remark: Mapped[str | None] = mapped_column(String(255), nullable=True)
    order: Mapped[int] = mapped_column(Integer, default=1)
    site_id: Mapped[int] = mapped_column(ForeignKey("scada_site.id"), nullable=False)


class ScadaRule(Base):
    __tablename__ = "scada_rule"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    variable_id: Mapped[int] = mapped_column(ForeignKey("scada_variable.id"), nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[str] = mapped_column(Text, default="")
    alert_type: Mapped[str] = mapped_column(String(255), default="gt")
    alert_level: Mapped[str] = mapped_column(String(255), default="warning")
    threshold: Mapped[float] = mapped_column(Float, default=0.0)
    state: Mapped[int] = mapped_column(Integer, default=1)
    weight: Mapped[float] = mapped_column(Float, default=1.0)
    duration: Mapped[str] = mapped_column(String(20), default="0s")


class ScadaNotify(Base):
    __tablename__ = "scada_notify"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    external_id: Mapped[str] = mapped_column(String(255), index=True, nullable=False)
    level: Mapped[str] = mapped_column(String(255), default="warning")
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    content: Mapped[str] = mapped_column(Text, default="")
    source: Mapped[str] = mapped_column(String(255), default="")
    notified_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    ack: Mapped[bool] = mapped_column(Boolean, default=False)
    ack_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    meta: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)


class ScadaSiteVideoSource(Base):
    __tablename__ = "scada_sitevideosource"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    device_id: Mapped[str] = mapped_column(String(255), nullable=False)
    device_type: Mapped[str] = mapped_column(String(255), default="")
    channel: Mapped[str] = mapped_column(String(255), default="1")
    status: Mapped[int] = mapped_column(Integer, default=1)
    site_id: Mapped[int] = mapped_column(ForeignKey("scada_site.id"), nullable=False)
    source_type: Mapped[str] = mapped_column(String(100), default="YS")


class ScadaDashboardCard(Base):
    __tablename__ = "scada_dashboardcard"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    site_id: Mapped[int] = mapped_column(ForeignKey("scada_site.id"), nullable=False)
    variable_id: Mapped[int] = mapped_column(Integer, nullable=False)
    variable_name: Mapped[str] = mapped_column(String(255), nullable=False)
    title: Mapped[str] = mapped_column(String(255), default="")
    card_type: Mapped[str] = mapped_column(String(20), default="number")
    config: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    position: Mapped[int] = mapped_column(Integer, default=0)
    layout: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
