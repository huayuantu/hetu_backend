from datetime import datetime

from pydantic import BaseModel, Field, field_validator


class PortalLeadCreateIn(BaseModel):
    org_name: str = Field(..., min_length=2, max_length=128, description="养殖企业或环保站名称")
    contact: str = Field(..., min_length=3, max_length=128, description="联系人与手机号/邮箱")
    note: str = Field(default="", max_length=1000, description="补充需求或现有 PLC 品牌")
    source_host: str = Field(default="hetu.xinhong.tech", max_length=128)

    @field_validator("org_name", "contact", "note", "source_host", mode="before")
    @classmethod
    def _strip_text(cls, v: object) -> str:
        return str(v).strip() if v is not None else ""


class PortalLeadOut(BaseModel):
    id: int
    org_name: str
    contact: str
    note: str
    source_host: str
    status: str
    created_at: datetime


class PortalLeadListOut(BaseModel):
    total: int
    items: list[PortalLeadOut]
