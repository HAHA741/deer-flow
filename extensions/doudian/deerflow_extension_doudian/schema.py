from datetime import date, datetime
from typing import Annotated, Literal
from uuid import uuid4
from zoneinfo import ZoneInfo

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StrictStr, field_validator, model_validator

SHANGHAI = ZoneInfo("Asia/Shanghai")
METRIC_VERSION = "paid_units_v1"


def shanghai_now():
    return datetime.now(SHANGHAI)


class Fields(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Empty(Fields):
    pass


class ProductSearch(Fields):
    query: StrictStr = Field(default="", max_length=200)
    cursor: StrictStr | None = Field(default=None, max_length=128)


def calendar_date(value):
    if not isinstance(value, str) or len(value) != 10 or date.fromisoformat(value).isoformat() != value:
        raise ValueError("Expected YYYY-MM-DD")
    return value


class OrderShippingRequest(Fields):
    order_id: StrictStr | None = Field(default=None, pattern=r"^[0-9]{1,32}$", description="抖店父订单号，使用字符串。填写后查询单笔订单和全部包裹，省略其余参数。")
    order_status: Literal[1, 2, 3, 4, 5, 21, 22, 39, 101, 103, 105] | None = Field(
        default=None,
        description="列表筛选。1 待确认/待支付，2 待发货，3 已发货，4 已取消，5 已完成，21/22/39 分别是发货前/发货后/收货后退款完结，101 部分发货，103 部分支付，105 已支付。",
    )
    start_date: date | None = Field(default=None, description="按北京时间的订单更新时间筛选，格式 YYYY-MM-DD。默认在结束日期前推 6 天。")
    end_date: date | None = Field(default=None, description="列表结束日期，按北京时间，格式 YYYY-MM-DD，默认今天。")
    page: int | None = Field(default=None, strict=True, ge=0, le=99, description="列表页码，从 0 开始，默认 0。")
    page_size: int | None = Field(default=None, strict=True, ge=1, le=20, description="列表每页订单数，默认 10。")

    @field_validator("order_status", mode="before")
    @classmethod
    def valid_status(cls, value):
        if value is not None and type(value) is not int:
            raise ValueError("Expected an integer Doudian order status")
        return value

    @field_validator("start_date", "end_date", mode="before")
    @classmethod
    def valid_date(cls, value):
        return None if value is None else calendar_date(value)

    @model_validator(mode="after")
    def valid_query_mode(self):
        if self.order_id is not None and any(value is not None for value in (self.order_status, self.start_date, self.end_date, self.page, self.page_size)):
            raise ValueError("Order detail does not accept list filters")
        return self


def _unique_product_ids(identifiers):
    result = list(dict.fromkeys(identifiers))
    if len(result) > 20 or any(not identifier.strip() or len(identifier) > 128 for identifier in result):
        raise ValueError("Expected up to 20 product IDs")
    return result


ProductIds = Annotated[list[StrictStr], Field(min_length=1, max_length=200), AfterValidator(_unique_product_ids)]


class WeeklyReportRequest(Fields):
    end_date: date | None = None
    product_ids: ProductIds | None = Field(default=None, description="One to 20 distinct product IDs. Omit to report the whole shop.")

    @field_validator("end_date", mode="before")
    @classmethod
    def valid_date(cls, value):
        return None if value is None else calendar_date(value)


class WeeklySnapshotRequest(Fields):
    report_id: StrictStr = Field(pattern=r"^[0-9a-f]{32}$")


class SalesReportRequest(Fields):
    period: Literal["day", "week", "month", "year"] = Field(description="Beijing time. Day defaults to yesterday, week to the last seven complete days, month and year to the previous calendar month and year.")
    end_date: date | None = Field(default=None, description="Optional complete Beijing calendar date. For month or year, select the last date of that calendar period.")
    product_ids: ProductIds | None = Field(default=None, description="Omit for the entire shop, including products with zero sales.")
    include_skus: bool = Field(default=False, description="Include SKU detail when the user asks for it.")

    @field_validator("end_date", mode="before")
    @classmethod
    def valid_date(cls, value):
        return None if value is None else calendar_date(value)


class AnalysisRequest(Fields):
    product_ids: ProductIds
    start_date: date
    end_date: date
    granularity: Literal["total", "day", "month"] = "day"
    breakdown: Literal["product", "sku"] = "sku"
    metrics: list[StrictStr] = Field(min_length=1, max_length=5)
    comparison: Literal["none", "previous_equal_period", "previous_calendar_month"] = "none"

    @field_validator("start_date", "end_date", mode="before")
    @classmethod
    def valid_date(cls, value):
        return calendar_date(value)


class ResultRequest(Fields):
    result_id: StrictStr = Field(min_length=1, max_length=128)
    cursor: StrictStr | None = Field(default=None, max_length=128)


class JobRequest(Fields):
    job_id: StrictStr = Field(min_length=1, max_length=128)


class DateRange(Fields):
    start_date: date
    end_date: date


class MissingRange(DateRange):
    reason: str


class Coverage(Fields):
    status: Literal["complete", "incomplete"]
    covered_ranges: list[DateRange]
    missing_ranges: list[MissingRange]
    synced_through: str | None


class Metrics(Fields):
    paid_units: int


class RankedSku(Fields):
    product_id: str
    sku_id: str
    label: str
    paid_units: int
    share_pct: float


class PeakDay(Fields):
    date: date
    paid_units: int


class Facts(Fields):
    top_sku: RankedSku | None
    peak_day: PeakDay | None
    sku_totals: list[RankedSku] = Field(max_length=20)


class Comparison(DateRange):
    status: Literal["complete", "incomplete"]
    coverage: Coverage
    paid_units: int | None
    delta_units: int | None
    delta_pct: float | None


class AnalysisReady(Fields):
    status: Literal["ready"] = "ready"
    result_id: str
    source: Literal["real", "mock"]
    timezone: Literal["Asia/Shanghai"] = "Asia/Shanghai"
    metric_version: Literal["paid_units_v1"] = METRIC_VERSION
    period: DateRange
    coverage: Coverage
    totals: Metrics
    facts: Facts
    comparison: Comparison | None = None
    truncated: bool


class Bucket(DateRange):
    partial: bool = False


class GroupRow(Fields):
    bucket: Bucket
    product_id: str
    product_label: str
    sku_id: str | None
    sku_label: str | None
    metrics: Metrics


class AnalysisPage(AnalysisReady):
    rows: list[GroupRow]
    next_cursor: str | None


class SalesError(Exception):
    def __init__(self, code, message, *, coverage=None, retryable=False, next_action=None):
        super().__init__(message)
        self.code = code
        self.coverage = coverage
        self.retryable = retryable
        self.next_action = next_action

    def payload(self):
        result = {
            "status": "error",
            "code": self.code,
            "message": str(self),
            "retryable": self.retryable,
            "trace_id": uuid4().hex,
        }
        if self.coverage is not None:
            result["coverage"] = self.coverage.model_dump(mode="json")
        if self.next_action is not None:
            result["next_action"] = self.next_action
        return result
