from sqlalchemy import Boolean, ForeignKey, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class SysUser(Base):
    __tablename__ = "sys_user"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    username: Mapped[str] = mapped_column(String(255), unique=True, nullable=False)
    password: Mapped[str] = mapped_column(String(255), nullable=False)
    nickname: Mapped[str] = mapped_column(String(255), default="")
    mobile: Mapped[str | None] = mapped_column(String(20), nullable=True)
    email: Mapped[str | None] = mapped_column(String(254), nullable=True)
    status: Mapped[int] = mapped_column(Integer, default=1)


class ScadaSite(Base):
    __tablename__ = "scada_site"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(255), unique=True, nullable=False)
    status: Mapped[int] = mapped_column(Integer, default=1)


class ScadaModule(Base):
    __tablename__ = "scada_module"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(255), unique=True, nullable=False)
    module_number: Mapped[str] = mapped_column(String(255), unique=True, nullable=False)
    module_secret: Mapped[str] = mapped_column(String(255), nullable=False)
    module_url: Mapped[str] = mapped_column(String(255), nullable=False)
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
    module_id: Mapped[int] = mapped_column(ForeignKey("scada_module.id"), nullable=False)
