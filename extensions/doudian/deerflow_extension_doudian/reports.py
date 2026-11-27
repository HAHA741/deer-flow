from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping
from datetime import date, timedelta

from deerflow_extension_api.plugins import (
    ModelTool,
    PluginToolResult,
    ScheduledTaskFailure,
    ScheduledTaskResult,
    ScheduledTaskType,
)
from pydantic import Field, StrictStr, ValidationError

from .analysis import analyze
from .schema import METRIC_VERSION, AnalysisRequest, Fields, ResultRequest, SalesError


class PrepareReport(Fields):
    product_id: StrictStr = Field(min_length=1, max_length=128)
    daily_time: StrictStr = Field(pattern=r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")


class Reports:
    def __init__(self, sales):
        self.sales = sales

    def declaration(self):
        return ScheduledTaskType("sku_daily_report", "Asia/Shanghai", self.prepare, self.execute)

    def model_tool(self):
        return ModelTool(
            "create_sales_report_schedule",
            "Prepare a daily SKU paid-unit report for a confirmed product ID and Beijing HH:MM. Reuse the confirmed product from this conversation. "
            "If the user changes the time before confirming, prepare a new draft and tell the user to confirm the latest draft. "
            "The user must confirm the draft in the browser before the schedule exists.",
            PrepareReport.model_json_schema(),
            self.prepare_tool,
            response_format="content_and_artifact",
        )

    async def prepare_tool(self, payload, context):
        if context.prepare_scheduled_task is None:
            return PluginToolResult("SCHEDULE_UNAVAILABLE. Use a signed-in interactive conversation with scheduling enabled.")
        try:
            request = PrepareReport.model_validate(payload)
            draft = await context.prepare_scheduled_task(
                "sku_daily_report",
                {"product_id": request.product_id},
                request.daily_time,
            )
        except (ValidationError, ScheduledTaskFailure, ValueError) as exc:
            message = str(exc) if isinstance(exc, ScheduledTaskFailure) else "INVALID_REPORT_PARAMETERS"
            return PluginToolResult(message)
        if not draft.get("draft_id"):
            return PluginToolResult(json.dumps(draft, ensure_ascii=False))
        path = "/workspace/scheduled-tasks?draft=" + draft["draft_id"]
        return PluginToolResult(
            f"已准备日报草稿。请打开 [确认定时日报]({path}) 核对并确认。",
            {
                "scheduled_extension_draft": {
                    "id": draft["draft_id"],
                    "title": draft["title"],
                    "time": draft["daily_time"],
                }
            },
        )

    async def prepare(self, owner, parameters):
        return await asyncio.to_thread(self._validate, owner, parameters)

    def _validate(self, owner, parameters):
        if owner != self.sales.owner or not isinstance(parameters, Mapping):
            raise ScheduledTaskFailure("NOT_FOUND")
        product_id = parameters.get("product_id")
        if not isinstance(product_id, str) or not 1 <= len(product_id) <= 128:
            raise ScheduledTaskFailure("UNKNOWN_PRODUCT")
        with self.sales.repository.transaction() as db:
            binding = self.sales.repository.binding(db, owner)
            if binding is None:
                raise ScheduledTaskFailure("NOT_CONNECTED")
            row = db.execute(
                "SELECT title FROM product WHERE binding_id=? AND id=?",
                (binding["id"], product_id),
            ).fetchone()
            if row is None:
                raise ScheduledTaskFailure("UNKNOWN_PRODUCT")
            frozen = {
                "product_id": product_id,
                "binding_id": binding["id"],
                "source": self.sales.source.source,
                "metric_version": METRIC_VERSION,
            }
            if set(parameters) != {"product_id"} and dict(parameters) != frozen:
                raise ScheduledTaskFailure("BINDING_CHANGED")
            return {
                "title": f"{row['title']} SKU 日报"[:255],
                "product_title": row["title"],
                "parameters": frozen,
            }

    async def execute(self, parameters, context):
        return await asyncio.to_thread(self._generate, parameters, context)

    def _generate(self, parameters, context):
        validated = self._validate(context.owner_id, parameters)
        now = self.sales.clock()
        day = context.business_date
        try:
            if date.fromisoformat(day) == now.date() - timedelta(days=1):
                self.sales.refresh_connection()
            request = AnalysisRequest.model_validate(
                {
                    "product_ids": [parameters["product_id"]],
                    "start_date": day,
                    "end_date": day,
                    "granularity": "total",
                    "breakdown": "sku",
                    "metrics": ["paid_units"],
                }
            )
            analysis = analyze(
                self.sales.repository,
                context.owner_id,
                request,
                parameters["source"],
                now,
                expected_binding_id=parameters["binding_id"],
            )
            page = self.sales.repository.result_page(
                context.owner_id,
                parameters["binding_id"],
                ResultRequest(result_id=analysis["result_id"]),
                now,
            )
            rows = list(page["rows"])
            while page["next_cursor"] is not None:
                page = self.sales.repository.result_page(
                    context.owner_id,
                    parameters["binding_id"],
                    ResultRequest(result_id=analysis["result_id"], cursor=page["next_cursor"]),
                    now,
                )
                rows.extend(page["rows"])
        except SalesError as exc:
            raise ScheduledTaskFailure(exc.code) from exc
        product_title = validated["product_title"]
        total = analysis["totals"]["paid_units"]
        breakdown = [[row["sku_label"] or row["sku_id"], str(row["metrics"]["paid_units"])] for row in rows]
        synced_through = analysis["coverage"]["synced_through"]
        fields = [
            ["商品", product_title],
            ["统计日期（北京时间）", day],
            ["支付件数", str(total)],
            ["统计口径", METRIC_VERSION],
            ["数据同步截止", synced_through or "未知"],
            ["生成时间", now.isoformat()],
            ["数据来源", "模拟数据" if parameters["source"] == "mock" else "抖店"],
        ]
        snapshot = {
            "title": validated["title"],
            "business_date": day,
            "source": parameters["source"],
            "product_id": parameters["product_id"],
            "paid_units": total,
            "synced_through": synced_through,
            "generated_at": now.isoformat(),
            "fields": fields,
            "columns": ["规格", "支付件数"],
            "rows": breakdown,
        }
        message = "\n".join(
            [
                validated["title"],
                *(f"{label}：{value}" for label, value in fields),
                *(f"{sku}：{quantity} 件" for sku, quantity in breakdown),
            ]
        )
        return ScheduledTaskResult(snapshot, message)
