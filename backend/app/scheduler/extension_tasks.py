"""Host admission and display contracts for daily extension schedules."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from deerflow_extension_api.plugins import ScheduledTaskContext, ScheduledTaskResult
from sqlalchemy import select

from deerflow.persistence.channel_connections.model import ChannelConnectionRow
from deerflow.persistence.scheduled_task_runs.finalization import utc
from deerflow.scheduler.schedules import next_run_at

_CLOCK = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]")
BUSINESS_EVENT = "extension_task_completed"


def resolve_type(extensions, namespace, name):
    for _, plugin in getattr(extensions, "plugins", ()):
        if plugin.namespace == namespace and plugin.enabled:
            return next((item for item in plugin.scheduled_tasks if item.name == name), None)
    return None


def is_private_feishu(connection):
    metadata = connection.get("metadata")
    return connection.get("provider") == "feishu" and connection.get("status") == "connected" and bool(connection.get("external_account_id")) and isinstance(metadata, Mapping) and metadata.get("chat_type") == "p2p"


def json_object(value, *, limit):
    if not isinstance(value, Mapping):
        raise ValueError("Expected a JSON object")
    encoded = json.dumps(dict(value), ensure_ascii=False, allow_nan=False, sort_keys=True)
    if len(encoded.encode()) > limit:
        raise ValueError("Extension payload exceeds the size budget")
    return json.loads(encoded)


async def prepare_draft(
    repo,
    connection_repo,
    task_type,
    *,
    namespace,
    owner_id,
    thread_id,
    assistant_id,
    run_id,
    parameters,
    clock,
    now,
):
    if not isinstance(clock, str) or not _CLOCK.fullmatch(clock):
        raise ValueError("invalid_daily_time")
    data = json_object(await task_type.prepare(owner_id, parameters), limit=8192)
    if not isinstance(data.get("title"), str) or not 1 <= len(data["title"]) <= 255:
        raise ValueError("invalid_task_title")
    if not isinstance(data.get("parameters"), dict):
        raise ValueError("invalid_task_parameters")
    connections = await connection_repo.list_connections(owner_id) if connection_repo is not None else []
    eligible = [item for item in connections if isinstance(item, Mapping) and item.get("owner_user_id") == owner_id and is_private_feishu(item)]
    target = {"id": eligible[0]["id"], "recipient": eligible[0]["external_account_id"]} if len(eligible) == 1 else None
    extension_task = {
        "namespace": namespace,
        "type": task_type.name,
        "parameters": data["parameters"],
        "target": target,
    }
    definition = {
        "extension_task": extension_task,
        "timezone": task_type.timezone,
        "clock": clock,
        "title": data["title"],
        "assistant_id": assistant_id,
        "origin_thread_id": thread_id,
    }
    identity = json.dumps(
        [owner_id, run_id, namespace, task_type.name, data["parameters"], clock],
        sort_keys=True,
    )
    draft_id = hashlib.sha256(identity.encode()).hexdigest()[:48]
    draft = await repo.save_extension_draft(draft_id, owner_id, definition, now + timedelta(minutes=15))
    return draft_view(draft)


def draft_view(draft):
    info = draft["definition"]
    return {
        "draft_id": draft["id"],
        "version": 1,
        "title": info["title"],
        "daily_time": info["clock"],
        "timezone": info["timezone"],
        "assistant_id": info["assistant_id"],
        "delivery": "feishu_private" if info["extension_task"].get("target") else "web",
        "task_id": draft["confirmed_task_id"],
    }


def daily_schedule(clock):
    hour, minute = map(int, clock.split(":"))
    return {"cron": f"{minute} {hour} * * *"}


def freeze_execution(task, trigger, now):
    definition = task["extension_task"]
    zone = ZoneInfo(task["timezone"])
    planned = now
    next_at = None
    if trigger == "scheduled":
        cursor = utc(datetime.fromisoformat(task["next_run_at"]))
        local = now.astimezone(zone)
        start = cursor.astimezone(zone)
        latest = local.replace(hour=start.hour, minute=start.minute, second=0, microsecond=0)
        if latest > local:
            latest -= timedelta(days=1)
        planned = max(cursor, latest.astimezone(UTC))
        next_at = next_run_at("cron", task["schedule_spec"], task["timezone"], now=now)
    execution = {
        **definition,
        "planned_at": planned.isoformat(),
        "business_date": (planned.astimezone(zone).date() - timedelta(days=1)).isoformat(),
        "owner_id": task["user_id"],
        "assistant_id": task["assistant_id"],
    }
    return execution, next_at


async def execute_extension(task_type, occurrence_id, execution):
    result = await task_type.execute(
        execution["parameters"],
        ScheduledTaskContext(
            owner_id=execution["owner_id"],
            assistant_id=execution["assistant_id"],
            occurrence_id=occurrence_id,
            planned_at=execution["planned_at"],
            business_date=execution["business_date"],
        ),
    )
    if not isinstance(result, ScheduledTaskResult):
        raise ValueError("invalid_extension_result")
    snapshot = json_object(result.snapshot, limit=65536)
    if snapshot.get("business_date") != execution["business_date"] or not isinstance(snapshot.get("title"), str):
        raise ValueError("invalid_report_date_or_title")
    columns = snapshot.get("columns")
    rows = snapshot.get("rows")
    fields = snapshot.get("fields")
    if not _text_cells(columns) or not isinstance(rows, list) or not isinstance(fields, list) or (any(not _text_cells(row) or len(row) != len(columns) for row in rows) or any(not _text_cells(field) or len(field) != 2 for field in fields)):
        raise ValueError("invalid_report_table")
    if not isinstance(result.notification, str) or not result.notification or len(result.notification.encode()) > 12000:
        raise ValueError("invalid_extension_notification")
    return {
        "report_id": occurrence_id,
        "snapshot": snapshot,
        "notification": result.notification,
    }


def _text_cells(cells):
    return isinstance(cells, list) and all(isinstance(cell, str) for cell in cells)


async def enqueue_extension_notice(outbox, session, task, occurrence, *, now):
    if occurrence is None or occurrence.trigger != "scheduled" or occurrence.status != "success" or not occurrence.business_result:
        return
    target = occurrence.extension_execution.get("target")
    if target is None:
        return
    binding = await session.scalar(select(ChannelConnectionRow).where(ChannelConnectionRow.id == target["id"]))
    if binding is None or binding.owner_user_id != task.user_id or binding.external_account_id != target["recipient"]:
        return
    await outbox.enqueue_in_session(
        session,
        task_id=task.id,
        task_run_id=occurrence.id,
        run_id=None,
        event=BUSINESS_EVENT,
        provider="feishu",
        target=binding.external_account_id,
        owner_user_id=task.user_id,
        payload={
            "binding_id": target["id"],
            "text": occurrence.business_result["notification"],
        },
        available_at=now,
    )
