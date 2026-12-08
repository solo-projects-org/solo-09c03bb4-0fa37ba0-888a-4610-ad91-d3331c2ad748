"""API 请求模型。响应统一用 dict 序列化，便于携带核算明细。"""

from __future__ import annotations

from typing import Literal, Optional

from pydantic import BaseModel, Field, field_validator
from pydantic import AliasChoices

from .timeutil import TimeParseError, parse_hour


class SiteCreate(BaseModel):
    site_id: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_\-]+$")
    name: Optional[str] = Field(default=None, max_length=128)


class ActivityCreate(BaseModel):
    site_id: str = Field(min_length=1, max_length=64)
    activity_date: str = Field(description="UTC 日历日 YYYY-MM-DD")
    start_hour: int = Field(ge=0, le=23)
    end_hour: int = Field(ge=1, le=24)
    activity_id: Optional[str] = Field(default=None, max_length=96)
    note: str = Field(default="", max_length=500)

    @field_validator("activity_date")
    @classmethod
    def _check_date(cls, v: str) -> str:
        from .timeutil import parse_date

        parse_date(v)
        return v

    def model_post_init(self, __context: object) -> None:
        if self.start_hour >= self.end_hour:
            from .errors import ValidationError

            raise ValidationError(
                "活动必须覆盖至少一个整点小时：start_hour 必须小于 end_hour",
                {"start_hour": self.start_hour, "end_hour": self.end_hour},
            )


class ReadingCreate(BaseModel):
    site_id: str = Field(min_length=1, max_length=64)
    hour: str = Field(description="UTC 整点，如 2026-11-18T11:00:00Z")
    kwh: float = Field(ge=0)
    report_type: Literal["initial", "supplement"] = "initial"
    submitted_by: str = Field(default="", max_length=128)
    note: str = Field(default="", max_length=500)

    @field_validator("hour")
    @classmethod
    def _check_hour(cls, v: str) -> str:
        try:
            return parse_hour(v)
        except TimeParseError as exc:
            from .errors import ValidationError

            raise ValidationError(str(exc)) from exc


class BulkReadingCreate(BaseModel):
    readings: list[ReadingCreate] = Field(min_length=1, max_length=2000)


class CorrectionCreate(BaseModel):
    site_id: str = Field(min_length=1, max_length=64)
    hour: str
    kwh: float = Field(ge=0)
    submitted_by: str = Field(default="", max_length=128)
    note: str = Field(default="", max_length=500)

    @field_validator("hour")
    @classmethod
    def _check_hour(cls, v: str) -> str:
        try:
            return parse_hour(v)
        except TimeParseError as exc:
            from .errors import ValidationError

            raise ValidationError(str(exc)) from exc


class ReviewAction(BaseModel):
    reviewed_by: str = Field(default="", max_length=128)
    note: str = Field(default="", max_length=500)
    reason: Optional[str] = Field(default=None, max_length=500)


# --------------------------------------------------------------------------- #
# 复议（旧改报重新审理）
# --------------------------------------------------------------------------- #

class ReconsiderationCreate(BaseModel):
    """凭原报告号对一笔已通过/已退回的旧改报发起复议。"""

    report_id: str = Field(
        min_length=1,
        max_length=64,
        description="原报告号：被复议的旧改报 reading_reports.report_id",
    )
    initiated_by: str = Field(default="", max_length=128)
    reason: str = Field(default="", max_length=1000, description="发起复议的理由/新证据")


class ReconsiderationRoundCreate(BaseModel):
    """在已有复议案件上开启新一轮（上一轮若未决定则置为 superseded）。"""

    opened_by: str = Field(default="", max_length=128)
    reason: str = Field(default="", max_length=1000)


class ReconsiderationStart(BaseModel):
    """路径式发起复议的请求体（原报告号在路径中）。"""

    initiated_by: str = Field(default="", max_length=128)
    reason: str = Field(default="", max_length=1000)


class ReconsiderationDecisionCreate(BaseModel):
    """提交复议决定。必须带本轮编号 round_no；旧轮次编号会被服务端拒绝且不能结案。

    为兼容不同调用习惯，轮次字段同时接受 ``round_number`` / ``round`` /
    ``current_round`` 别名；结论字段同时接受 ``outcome`` / ``result`` 与
    ``approved`` / ``rejected`` 取值。
    """

    round_no: int = Field(
        ge=1,
        validation_alias=AliasChoices("round_no", "round_number", "round", "current_round"),
        description="本轮编号（发起复议/开新一轮时返回的 current_round）",
    )
    decision: Literal["approve", "reject", "approved", "rejected"] = Field(
        validation_alias=AliasChoices("decision", "outcome", "result"),
        description="复议结论：approve=支持旧改报（翻为已通过）；reject=不支持（翻为退回）",
    )
    decided_by: str = Field(default="", max_length=128)
    note: str = Field(default="", max_length=1000)

    def normalized_decision(self) -> str:
        return "approve" if self.decision in ("approve", "approved") else "reject"


class ReconsiderationApproveAction(BaseModel):
    """复议通过快捷入口（等价于 decisions + decision=approve，但仍须带本轮编号）。"""

    round_no: int = Field(
        ge=1,
        validation_alias=AliasChoices("round_no", "round_number", "round", "current_round"),
    )
    decided_by: str = Field(default="", max_length=128)
    note: str = Field(default="", max_length=1000)


class ReconsiderationRejectAction(BaseModel):
    """复议驳回快捷入口（等价于 decisions + decision=reject，但仍须带本轮编号）。"""

    round_no: int = Field(
        ge=1,
        validation_alias=AliasChoices("round_no", "round_number", "round", "current_round"),
    )
    decided_by: str = Field(default="", max_length=128)
    note: str = Field(default="", max_length=1000)
