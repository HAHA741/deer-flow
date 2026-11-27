from pathlib import Path
from urllib.parse import urlsplit

from deerflow_extension_api import extension
from deerflow_extension_api.plugins import (
    BackendAction,
    BrowserAssets,
    PluginContribution,
)

from .actions import REQUESTS, Sales
from .mock import MockOrderSource
from .reports import Reports
from .repository import Repository
from .schema import shanghai_now
from .sync import SyncService
from .tools import model_tools


@extension(api="0.2.13", name="doudian")
def install(registry, config):
    enabled = config.get("enabled", False)
    if type(enabled) is not bool:
        raise ValueError("enabled must be a boolean")
    if not enabled:
        return
    if config.get("source", "mock") != "mock":
        raise ValueError("Doudian currently supports only source=mock")
    owner = config.get("owner_id")
    storage_path = config.get("storage_path")
    allow_group_reads = config.get("allow_feishu_group_reads", False)
    if type(allow_group_reads) is not bool:
        raise ValueError("allow_feishu_group_reads must be a boolean")
    if not isinstance(owner, str) or not owner.strip() or not isinstance(storage_path, str):
        raise ValueError("Configure owner_id and an absolute storage_path at deployment")
    report_web_origin = config.get("report_web_origin")
    if report_web_origin is not None:
        if not isinstance(report_web_origin, str) or any(char.isspace() for char in report_web_origin):
            raise ValueError("report_web_origin must be an HTTP(S) origin")
        url = urlsplit(report_web_origin)
        if url.scheme not in {"http", "https"} or not url.hostname or url.username is not None or url.path not in {"", "/"} or url.query or url.fragment:
            raise ValueError("report_web_origin must be an HTTP(S) origin")
        report_web_origin = f"{url.scheme}://{url.netloc}"
    source = MockOrderSource(shanghai_now)
    sales = Sales(Repository(storage_path, source.source), source, owner, shanghai_now, allow_feishu_group_reads=allow_group_reads, report_web_origin=report_web_origin)
    reports = Reports(sales)
    contribution = PluginContribution(
        namespace="doudian",
        title="抖店助手",
        enabled=True,
        description="查询商品销量、订单状态和发货包裹",
        frontend=BrowserAssets("doudian.v1", Path(__file__).parent),
        backend=tuple(BackendAction(name, sales.handler(name)) for name in REQUESTS),
        tools=(*model_tools(sales), reports.model_tool()),
        scheduled_tasks=(reports.declaration(),),
    )
    if registry.plugin(contribution) is not True:
        raise RuntimeError("The host does not support the Doudian browser and tool contract")
    registry.service(SyncService(sales))
