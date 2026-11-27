import asyncio
from datetime import datetime, time, timedelta
from threading import Lock

from deerflow_extension_api.plugins import ToolContext
from pydantic import ValidationError

from .analysis import analyze
from .schema import (
    SHANGHAI,
    AnalysisPage,
    AnalysisRequest,
    Empty,
    JobRequest,
    OrderShippingRequest,
    ProductSearch,
    ResultRequest,
    SalesError,
    SalesReportRequest,
    WeeklyReportRequest,
    WeeklySnapshotRequest,
)
from .sync import synchronize
from .weekly_report import report_end_date, sales_report, weekly_report

SALES_REPORT_ACTION = "get_sales_report"
ORDER_SHIPPING_ACTION = "query_order_shipping"
GROUP_READ_ACTIONS = frozenset({ORDER_SHIPPING_ACTION, SALES_REPORT_ACTION, "search_products"})

REQUESTS = {
    "get_connection": Empty,
    "begin_connection": Empty,
    "check_connection": Empty,
    "search_products": ProductSearch,
    ORDER_SHIPPING_ACTION: OrderShippingRequest,
    "analyze_sales": AnalysisRequest,
    "get_analysis_status": JobRequest,
    "get_analysis_result": ResultRequest,
    SALES_REPORT_ACTION: SalesReportRequest,
    "get_weekly_sales_report": WeeklyReportRequest,
    "get_weekly_report_snapshot": WeeklySnapshotRequest,
}


class Sales:
    def __init__(self, repository, source, owner, clock, *, allow_feishu_group_reads=False, report_web_origin=None):
        self.repository = repository
        self.source = source
        self.owner = owner
        self.clock = clock
        self.allow_feishu_group_reads = allow_feishu_group_reads and source.source == "mock"
        self.report_web_origin = report_web_origin
        self.sync_lock = Lock()

    def handler(self, action):
        async def handle(payload, context):
            try:
                owner = context.principal.user_id
                if isinstance(context, ToolContext) and context.open_group_chat:
                    if not self.allow_feishu_group_reads or action not in GROUP_READ_ACTIONS:
                        raise SalesError("NOT_FOUND", "此查询未对飞书群开放")
                    owner = self.owner
                elif not owner or owner != self.owner:
                    raise SalesError("NOT_FOUND", "当前账号没有店铺绑定权限")
                request = REQUESTS[action].model_validate(payload)
                if action == SALES_REPORT_ACTION and isinstance(context, ToolContext):
                    link_origin = None if context.open_group_chat else self.report_web_origin if context.channel_name else ""
                    return await asyncio.to_thread(self.get_sales_report, owner, request, link_origin=link_origin)
                return await asyncio.to_thread(getattr(self, action), owner, request)
            except ValidationError:
                return SalesError("INVALID_ARGUMENT", "请求参数格式有误").payload()
            except SalesError as error:
                return error.payload()

        return handle

    def begin_connection(self, owner, request):
        return {"source": self.source.source, "message": "同步模拟订单并连接样本店铺"}

    def check_connection(self, owner, request):
        with self.sync_lock:
            self.sync_yesterday(owner)
        return self.get_connection(owner, request)

    def refresh_connection(self):
        with self.sync_lock:
            with self.repository.transaction() as db:
                binding = self.repository.binding(db, self.owner)
            if binding is not None:
                self.sync_yesterday(self.owner)

    def sync_yesterday(self, owner):
        now = self.clock()
        synchronize(self.repository, self.source, owner, now.date() - timedelta(days=1), now)

    def get_connection(self, owner, request):
        with self.repository.transaction() as db:
            binding = self.repository.binding(db, owner)
            return {
                "source": self.source.source,
                "status": "connected" if binding else "disconnected",
                "shop_name": binding["shop_name"] if binding else None,
                "checked_at": binding["checked_at"] if binding else None,
                "coverage": [
                    dict(row)
                    for row in db.execute(
                        "SELECT day,synced_through FROM coverage WHERE binding_id=? ORDER BY day DESC LIMIT 30",
                        (binding["id"],),
                    )
                ]
                if binding
                else [],
            }

    def search_products(self, owner, request):
        with self.repository.transaction() as db:
            binding = self.repository.binding(db, owner)
            if binding is None:
                raise SalesError("NOT_CONNECTED", "请先连接店铺")
            rows = db.execute(
                """SELECT id AS product_id,title,status FROM product
                   WHERE binding_id=? AND id>? AND
                   (instr(lower(title),lower(?))>0 OR instr(lower(id),lower(?))>0 OR ?='')
                   ORDER BY id LIMIT 21""",
                (
                    binding["id"],
                    request.cursor or "",
                    request.query,
                    request.query,
                    request.query,
                ),
            ).fetchall()
            return {
                "items": [dict(row) for row in rows[:20]],
                "next_cursor": rows[19]["product_id"] if len(rows) > 20 else None,
                "source": self.source.source,
            }

    def query_order_shipping(self, owner, request):
        with self.repository.transaction() as db:
            binding = self.repository.binding(db, owner)
        if binding is None:
            raise SalesError("NOT_CONNECTED", "请先连接店铺")
        if binding["shop_id"] != self.source.shop_id:
            raise SalesError("BINDING_CHANGED", "店铺绑定已变更，请重新连接")

        result = {"source": self.source.source, "shop_name": binding["shop_name"], "timezone": SHANGHAI.key}
        if request.order_id is not None:
            return {**result, **self.source.order_shipping(request.order_id)}

        now = self.clock().astimezone(SHANGHAI)
        end_date = request.end_date or now.date()
        earliest = now.date() - timedelta(days=89)
        if not earliest <= end_date <= now.date():
            raise SalesError("INVALID_ARGUMENT", "请选择最近 90 个北京时间自然日内的订单更新时间")
        start_date = request.start_date or max(earliest, end_date - timedelta(days=6))
        if not earliest <= start_date <= end_date:
            raise SalesError("INVALID_ARGUMENT", "请核对开始和结束日期，查询范围为最近 90 个北京时间自然日")
        start = datetime.combine(start_date, time.min, SHANGHAI)
        end = min(now, datetime.combine(end_date, time.max, SHANGHAI))
        orders = self.source.shipping_orders(start, end, order_status=request.order_status, page=request.page or 0, page_size=request.page_size or 10)
        return {**result, "start_date": start_date.isoformat(), "end_date": end_date.isoformat(), **orders}

    def analyze_sales(self, owner, request):
        return analyze(self.repository, owner, request, self.source.source, self.clock())

    def get_weekly_sales_report(self, owner, request):
        return weekly_report(self.repository, owner, report_end_date(request, self.clock()), self.source.source, product_ids=request.product_ids)

    def get_sales_report(self, owner, request, *, link_origin=""):
        return sales_report(self.repository, owner, request, self.source.source, self.clock(), link_origin=link_origin)

    def get_weekly_report_snapshot(self, owner, request):
        return self.repository.weekly_snapshot(owner, request.report_id, self.clock())

    def get_analysis_status(self, owner, request):
        raise SalesError("NOT_FOUND", "补数任务不存在")

    def get_analysis_result(self, owner, request):
        with self.repository.transaction() as db:
            binding = self.repository.binding(db, owner)
        if binding is None:
            raise SalesError("NOT_FOUND", "分析结果不存在")
        page = self.repository.result_page(owner, binding["id"], request, self.clock())
        return AnalysisPage.model_validate(page).model_dump(mode="json")
