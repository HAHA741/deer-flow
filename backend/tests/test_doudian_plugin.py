import json
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from deerflow_extension_api.auth import (
    EXTENSION_PRINCIPAL_RESOLVER_KEY,
    ExtensionPrincipal,
)
from fastapi import FastAPI, Request
from httpx import ASGITransport, AsyncClient
from langchain_core.messages import AIMessage
from langgraph.graph import END, START, MessagesState, StateGraph
from langgraph.prebuilt import ToolNode

from app.gateway import authz
from app.gateway.routers.plugins import router
from deerflow.extensions.loader import ExtensionSpec, load_extensions
from deerflow.extensions.plugin_tools import build_plugin_tools, plugin_tool_name

YESTERDAY = "2026-11-25"
REQUEST = {
    "product_ids": ["mock-cod-fillet"],
    "start_date": YESTERDAY,
    "end_date": YESTERDAY,
    "metrics": ["paid_units"],
}
PREFIX = "/api/plugins/doudian/actions/"


@pytest.fixture
def integration(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "extensions/doudian"))
    import deerflow_extension_doudian as extension

    async def deployment_config():
        return SimpleNamespace(authorization=SimpleNamespace(enabled=False))

    monkeypatch.setattr(authz, "_plugin_app_config_async", deployment_config)

    time = [datetime(2026, 11, 26, 9, tzinfo=extension.shanghai_now().tzinfo)]
    monkeypatch.setattr(extension, "shanghai_now", lambda: time[0])
    spec = ExtensionSpec(
        use="deerflow_extension_doudian:install",
        config={
            "enabled": True,
            "storage_path": str(tmp_path / "shop.sqlite"),
            "owner_id": "alice",
            "allow_feishu_group_reads": True,
        },
        required=True,
    )
    extensions, diagnostics = load_extensions([spec])
    assert not diagnostics
    app = FastAPI()
    app.include_router(router)
    app.state.extensions = extensions

    def principal(request: Request):
        return ExtensionPrincipal(owner) if (owner := request.headers.get("x-test-user")) else None

    setattr(app.state, EXTENSION_PRINCIPAL_RESOLVER_KEY, principal)
    return app, extensions, time


@pytest.mark.asyncio
async def test_source_to_web_and_agent_uses_shared_paid_units(integration):
    app, extensions, _ = integration
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        headers={"x-test-user": "alice"},
    ) as web:
        plugins = (await web.get("/api/plugins")).json()
        assert [plugin["namespace"] for plugin in plugins] == ["doudian"]
        assert (await web.get(plugins[0]["entry"])).status_code == 200
        assert (await web.post(PREFIX + "get_connection", json={})).json()["status"] == "disconnected"
        for _ in range(2):
            connection = (await web.post(PREFIX + "check_connection", json={})).json()
            assert connection["source"] == "mock"
            assert connection["coverage"][0]["day"] == YESTERDAY
        products = (await web.post(PREFIX + "search_products", json={"query": "鳕鱼"})).json()
        assert [product["product_id"] for product in products["items"]] == REQUEST["product_ids"]
        catalog = (await web.post(PREFIX + "search_products", json={"query": ""})).json()
        assert len({product["product_id"] for product in catalog["items"]}) == 10
        for product in catalog["items"]:
            sample = (await web.post(PREFIX + "analyze_sales", json={**REQUEST, "product_ids": [product["product_id"]]})).json()
            assert 3 <= len(sample["facts"]["sku_totals"]) <= 4
            assert sample["totals"]["paid_units"] > 0
            if product["title"] == "鱿鱼条":
                assert {sku["label"]: sku["paid_units"] for sku in sample["facts"]["sku_totals"]} == {
                    "原味 / 100g": 3,
                    "原味 / 250g": 4,
                    "香辣 / 100g": 5,
                    "香辣 / 250g": 1,
                }
        result = (await web.post(PREFIX + "analyze_sales", json=REQUEST)).json()
        assert result["totals"] == {"paid_units": 3}
        page = (await web.post(PREFIX + "get_analysis_result", json={"result_id": result["result_id"]})).json()
        assert [row["metrics"]["paid_units"] for row in page["rows"]] == [2, 0, 1]
        assert page["result_id"] == result["result_id"]
        assert page["coverage"] == result["coverage"]

        denied = await web.post(
            PREFIX + "get_analysis_result",
            json={"result_id": result["result_id"]},
            headers={"x-test-user": "bob"},
        )
        assert denied.json()["code"] == "NOT_FOUND"

    graph = StateGraph(MessagesState)
    graph.add_node("tools", ToolNode(build_plugin_tools(extensions)))
    graph.add_edge(START, "tools")
    graph.add_edge("tools", END)
    message = AIMessage(
        content="",
        tool_calls=[
            {
                "id": "query",
                "name": plugin_tool_name("doudian", "analyze_sales"),
                "args": REQUEST,
            },
        ],
    )
    state = await graph.compile().ainvoke({"messages": [message]}, context={"user_id": "alice"})
    agent = json.loads(state["messages"][-1].content)
    for key in ("source", "totals", "coverage", "facts", "period"):
        assert agent[key] == result[key]
    assert {sku["label"]: sku["paid_units"] for sku in agent["facts"]["sku_totals"]} == {"100g": 2, "250g": 0, "500g": 1}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("command", "period", "start", "end", "open_group"),
    [
        ("生成商品日报", "day", YESTERDAY, YESTERDAY, False),
        ("@_user_1 生成商品周报", "week", "2026-11-19", YESTERDAY, False),
        ("生成商品月报", "month", "2026-10-01", "2026-10-31", False),
        ("生成商品年报", "year", "2025-01-01", "2025-12-31", False),
        ("查订单 9120261125000000003 的发货包裹", None, None, None, False),
        pytest.param("@_user_1 生成商品周报", "week", "2026-11-19", YESTERDAY, True, id="open-group-report-download"),
        pytest.param("@_user_1 查订单 9120261125000000003 的发货包裹", None, None, None, True, id="open-group-unbound"),
        pytest.param("@_user_1 你好", None, None, None, True, id="open-group-plain-chat"),
    ],
)
async def test_doudian_query_from_feishu_uses_one_tool(integration, tmp_path, monkeypatch, command, period, start, end, open_group):
    import asyncio
    from unittest.mock import AsyncMock, MagicMock

    from deerflow_extension_doudian.sync import synchronize
    from langchain.agents import create_agent
    from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
    from langchain_core.messages import ToolMessage
    from langchain_core.outputs import ChatGeneration, ChatResult
    from lark_oapi.api.im.v1 import CreateFileRequest, CreateFileRequestBody, PatchMessageRequest, PatchMessageRequestBody, ReplyMessageRequest, ReplyMessageRequestBody

    from app.channels.feishu import FeishuChannel
    from app.channels.manager import ChannelManager
    from app.channels.message_bus import MessageBus
    from app.channels.store import JsonChannelStore
    from app.gateway.services import inject_authenticated_user_context
    from deerflow.agents.lead_agent import agent as lead_agent
    from deerflow.config.app_config import AppConfig
    from deerflow.config.paths import Paths
    from deerflow.extensions import bind_agent_build_extensions
    from deerflow.runtime.serialization import serialize_channel_values_for_api

    monkeypatch.setattr("deerflow.config.paths._paths", Paths(base_dir=tmp_path / "data"))
    plain_chat = command.endswith("你好")
    action = "get_sales_report" if period else "query_order_shipping"
    args = {"period": period} if period else {"order_id": "9120261125000000003"}
    tool_name = plugin_tool_name("doudian", action)

    def response_text(result):
        if period:
            return result["markdown"]
        tracking_numbers = "、".join(package["tracking_no"] for package in result["packages"])
        return f"模拟数据 · {result['order_status_label']}，运单号 {tracking_numbers}"

    class OfflineModel(FakeMessagesListChatModel):
        def bind_tools(self, tools, **kwargs):
            tool_names = [tool.name for tool in tools]
            assert tool_names.count(tool_name) == 1
            assert plugin_tool_name("doudian", "get_weekly_sales_report") not in tool_names
            if open_group:
                assert set(tool_names) == {plugin_tool_name("doudian", name) for name in ("query_order_shipping", "search_products", "get_sales_report")}
            return self

        async def _agenerate(self, messages, **kwargs):
            last = messages[-1]
            if isinstance(last, ToolMessage):
                assert last.name == tool_name
                result = json.loads(last.content)
                if period == "week":
                    assert result["report_url"] is None
                    assert "[查看销量周报]" not in result["markdown"]
                response = AIMessage(content=response_text(result))
            else:
                assert last.text == command
                response = AIMessage(content="你好，有什么可以帮你？") if plain_chat else AIMessage(content="", tool_calls=[{"id": "doudian-query", "name": tool_name, "args": args}])
            return ChatResult(generations=[ChatGeneration(message=response)])

    app, extensions, clock = integration
    headers = {"x-test-user": "alice"}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test", headers=headers) as web:
        assert (await web.post(PREFIX + "check_connection", json={})).json()["status"] == "connected"
        if open_group and period == "week":
            ((_, worker),) = extensions.services
            sales = worker.sales
            for offset in range(1, 7):
                synchronize(sales.repository, sales.source, "alice", date.fromisoformat(end) - timedelta(days=offset), clock[0])
        expected = (await web.post(PREFIX + action, json=args)).json()
        assert expected["source"] == "mock"
        if period is None:
            assert expected["order_status"] == 3
            assert len(expected["packages"]) == 2
        else:
            assert expected["period"] == {"start_date": start, "end_date": end}
            if period == "day":
                summary = expected["summary"]
                assert summary["paid_units"] == 91
                assert summary["product_count"] == len(summary["products"]) == 10
                assert sum(product["paid_units"] for product in summary["products"]) == 91
            elif open_group and period == "week":
                assert expected["status"] == "ready"
                assert len(expected["summary"]["daily"]) == 7
                assert expected["summary"]["product_count"] == 10
            else:
                assert expected["status"] == "incomplete"
                assert expected["summary"] is None
                assert expected["coverage"]["missing_ranges"]

    graph = None if open_group else create_agent(OfflineModel(responses=[]), tools=build_plugin_tools(extensions))
    if open_group:
        config = AppConfig.model_validate(
            {
                "models": [{"name": "offline", "use": "langchain_openai.ChatOpenAI", "model": "offline"}],
                "sandbox": {"use": "deerflow.sandbox.local:LocalSandboxProvider"},
            }
        )
        monkeypatch.setattr(lead_agent, "create_chat_model", lambda **kwargs: OfflineModel(responses=[]))
        monkeypatch.setattr(lead_agent, "build_tracing_callbacks", lambda: [])
    bus = MessageBus()
    connection = {"id": "binding-1", "owner_user_id": "alice", "provider": "feishu", "status": "connected", "workspace_id": "chat-1"}
    repo = SimpleNamespace(
        find_connection_by_external_identity=AsyncMock(return_value=None if open_group else connection),
        get_thread_id=AsyncMock(return_value="report-thread"),
    )
    manager = ChannelManager(bus, JsonChannelStore(path=tmp_path / "channels.json"), connection_repo=repo, require_bound_identity=True)
    channel = FeishuChannel(bus, {"connection_repo": repo, "open_group_chat": open_group})
    channel._main_loop = asyncio.get_running_loop()
    channel._ReplyMessageRequest, channel._ReplyMessageRequestBody = ReplyMessageRequest, ReplyMessageRequestBody
    channel._PatchMessageRequest, channel._PatchMessageRequestBody = PatchMessageRequest, PatchMessageRequestBody
    channel._CreateFileRequest, channel._CreateFileRequestBody = CreateFileRequest, CreateFileRequestBody
    sdk = MagicMock()
    sdk.im.v1.message.reply.return_value = SimpleNamespace(success=lambda: True, data=SimpleNamespace(message_id="card-1"))
    sdk.im.v1.message.patch.return_value = SimpleNamespace(success=lambda: True)
    uploaded_files = []

    def upload_file(request):
        body = request.request_body
        uploaded_files.append((body.file_name, body.file.read().decode("utf-8")))
        return SimpleNamespace(success=lambda: True, data=SimpleNamespace(file_key="file-1"))

    sdk.im.v1.file.create.side_effect = upload_file
    channel._api_client = sdk
    final_sent = asyncio.Event()

    async def deliver(message):
        await channel._on_outbound(message)
        if message.is_final:
            final_sent.set()

    bus.subscribe_outbound(deliver)
    tool_calls = []

    async def stream(thread_id, assistant_id, *, input, context, **kwargs):
        assert input["messages"][0]["content"] == command
        if open_group:
            assert context["user_id"].startswith("feishu-group-")
            assert context["channel_user_id"] == "ou-1"
            signed = Request({"type": "http"})
            signed.state.auth_source = "internal"
            run_config = {"context": dict(context), "configurable": {"thread_id": thread_id}}
            inject_authenticated_user_context(run_config, signed, request_context=context)
            with bind_agent_build_extensions(extensions):
                group_graph = lead_agent.assemble_lead_agent(run_config, app_config=config).graph
            result = await group_graph.ainvoke(input, context=run_config["context"], config={"recursion_limit": 100})
        else:
            assert context["user_id"] == "alice"
            result = await graph.ainvoke(input, context=context, config={"recursion_limit": 100})
        tool_calls.extend(call for message in result["messages"] if isinstance(message, AIMessage) for call in message.tool_calls)
        yield SimpleNamespace(event="values", data=serialize_channel_values_for_api(result))

    manager._client = SimpleNamespace(
        threads=SimpleNamespace(create=AsyncMock(return_value={"thread_id": "report-thread"}), update=AsyncMock(), get=AsyncMock(return_value={"metadata": {}})),
        runs=SimpleNamespace(stream=stream),
    )
    event = SimpleNamespace(
        event=SimpleNamespace(
            message=SimpleNamespace(chat_id="chat-1", message_id="om-1", chat_type="group" if command.startswith("@") else "p2p", content=json.dumps({"text": command}), mentions=[SimpleNamespace(key="@_user_1")] if open_group else []),
            sender=SimpleNamespace(sender_id=SimpleNamespace(open_id="ou-1")),
        )
    )
    await manager.start()
    try:
        await asyncio.to_thread(channel._on_message, event)
        await asyncio.wait_for(final_sent.wait(), timeout=10)
    finally:
        await manager.stop()
        await channel.stop()

    assert [(call["name"], call["args"]) for call in tool_calls] == ([] if plain_chat else [(tool_name, args)])
    card = json.loads(sdk.im.v1.message.patch.call_args.args[0].request_body.content)
    expected_text = "你好，有什么可以帮你？" if plain_chat else response_text(expected).split("\n[查看销量周报](", 1)[0].strip()
    card_text = card["elements"][0]["content"].strip()
    if period:
        assert len(uploaded_files) == 1
        filename, markdown = uploaded_files[0]
        assert filename.endswith(f"-{end}.md")
        assert markdown.strip() == expected_text
        assert card_text.split("\n\nCreated File:", 1)[0].strip() == markdown.strip()
        reply = sdk.im.v1.message.reply.call_args.args[0]
        assert reply.message_id == "om-1"
        assert reply.request_body.msg_type == "file"
        assert json.loads(reply.request_body.content) == {"file_key": "file-1"}
    else:
        assert card_text == expected_text
        assert uploaded_files == []
    if open_group:
        repo.find_connection_by_external_identity.assert_not_awaited()


@pytest.mark.asyncio
async def test_weekly_chat_link_preserves_the_original_report_after_sync(integration):
    from urllib.parse import parse_qs, urlsplit

    from deerflow_extension_doudian.sync import synchronize

    app, extensions, clock = integration
    ((_, worker),) = extensions.services
    sales = worker.sales
    origin = "https://reports.example.com"
    sales.report_web_origin = origin
    tool_name = plugin_tool_name("doudian", "get_sales_report")
    graph = StateGraph(MessagesState)
    graph.add_node("tools", ToolNode(build_plugin_tools(extensions)))
    graph.add_edge(START, "tools")
    graph.add_edge("tools", END)
    request = {"period": "week", "product_ids": ["mock-cod-fillet"]}
    message = AIMessage(content="", tool_calls=[{"id": "weekly-report", "name": tool_name, "args": request}])
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test", headers={"x-test-user": "alice"}) as web:
        assert (await web.post(PREFIX + "check_connection", json={})).json()["status"] == "connected"
        result = await graph.compile().ainvoke({"messages": [message]}, context={"user_id": "alice", "channel_name": "feishu"})
        chat = json.loads(result["messages"][-1].content)
        assert chat["status"] == "incomplete"
        href = urlsplit(chat["report_url"])
        assert (href.scheme, href.netloc, href.path) == ("https", "reports.example.com", "/workspace/extensions/doudian/overview")
        params = parse_qs(href.query)
        assert params["weekly"] == [YESTERDAY] and params["product_id"] == request["product_ids"]
        assert f"[查看销量周报]({chat['report_url']})" in chat["markdown"]
        snapshot_request = {"report_id": params["report_id"][0]}
        denied = (await web.post(PREFIX + "get_weekly_report_snapshot", json=snapshot_request, headers={"x-test-user": "bob"})).json()
        assert denied["code"] == "NOT_FOUND"

        end_day = date.fromisoformat(YESTERDAY)
        for offset in range(1, 7):
            synchronize(sales.repository, sales.source, "alice", end_day - timedelta(days=offset), clock[0])
        current = (await web.post(PREFIX + "get_weekly_sales_report", json={"end_date": YESTERDAY, "product_ids": request["product_ids"]})).json()
        assert current["status"] == "ready"
        assert current["facts"]["paid_units"] == 21
        snapshot = (await web.post(PREFIX + "get_weekly_report_snapshot", json=snapshot_request)).json()
        for field in ("status", "period", "coverage", "scope", "summary", "comparison"):
            assert snapshot[field] == chat[field]
        assert snapshot["markdown"] == chat["markdown"].split("\n[查看销量周报](", 1)[0]

        browser_chat = (await web.post(PREFIX + "get_sales_report", json=request)).json()
        browser_link = urlsplit(browser_chat["report_url"])
        assert not browser_link.scheme and not browser_link.netloc
        browser_snapshot = (await web.post(PREFIX + "get_weekly_report_snapshot", json={"report_id": parse_qs(browser_link.query)["report_id"][0]})).json()
        assert browser_snapshot["summary"]["paid_units"] == current["facts"]["paid_units"]
        assert browser_snapshot["summary"]["daily"] == current["facts"]["daily"]
        assert browser_snapshot["comparison"] == current["comparison"]
        clock[0] += timedelta(hours=24)
        expired = (await web.post(PREFIX + "get_weekly_report_snapshot", json=snapshot_request)).json()
        assert expired["code"] == "NOT_FOUND"


@pytest.mark.parametrize(("auth_source", "channel_name", "expected"), [("internal", "feishu", True), ("internal", "slack", False), ("session", "feishu", False)])
def test_group_tool_authority_requires_internal_feishu_context(auth_source, channel_name, expected):
    from app.gateway.services import inject_authenticated_user_context

    forged = {"open_group_chat": True, "channel_name": channel_name}
    config = {"context": dict(forged), "configurable": dict(forged)}
    request = Request({"type": "http"})
    request.state.auth_source = auth_source
    inject_authenticated_user_context(config, request, request_context=forged)
    assert config["context"].get("open_group_chat", False) is expected
    assert "open_group_chat" not in config["configurable"]


@pytest.mark.asyncio
async def test_weekly_report_uses_verified_coverage_and_named_sku_dimensions(integration):
    from deerflow_extension_doudian.sync import synchronize

    app, extensions, clock = integration
    ((_, worker),) = extensions.services
    sales = worker.sales
    action = "get_weekly_sales_report"
    end = date.fromisoformat(YESTERDAY)
    graph = StateGraph(MessagesState)
    graph.add_node("tools", ToolNode(build_plugin_tools(extensions)))
    graph.add_edge(START, "tools")
    graph.add_edge("tools", END)
    compiled = graph.compile()
    message = AIMessage(content="", tool_calls=[{"id": "report", "name": plugin_tool_name("doudian", "get_sales_report"), "args": {"period": "week"}}])

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test", headers={"x-test-user": "alice"}) as web:
        await web.post(PREFIX + "check_connection", json={})
        incomplete = (await web.post(PREFIX + action, json={})).json()
        assert incomplete["status"] == "incomplete"
        assert incomplete["period"] == {"start_date": "2026-11-19", "end_date": YESTERDAY}
        assert incomplete["coverage"]["missing_ranges"][0]["end_date"] == "2026-11-24"
        assert incomplete["facts"] is None and incomplete["comparison"] is None
        assert all("rows" not in section for section in incomplete["sections"])
        state = await compiled.ainvoke({"messages": [message]}, context={"user_id": "alice"})
        agent = json.loads(state["messages"][-1].content)
        assert agent["status"] == "incomplete" and agent["coverage"] == incomplete["coverage"]
        assert agent["summary"] is None and agent["comparison"] is None
        for invalid, code in (("2026-11-26", "DATE_NOT_COMPLETE"), ("2026-11-27", "INVALID_DATE_RANGE"), ("yesterday", "INVALID_ARGUMENT")):
            assert (await web.post(PREFIX + action, json={"end_date": invalid})).json()["code"] == code

        for offset in range(1, 7):
            synchronize(sales.repository, sales.source, "alice", end - timedelta(days=offset), clock[0])
        report = (await web.post(PREFIX + action, json={"end_date": YESTERDAY})).json()
        assert report["status"] == "ready" and report["source"] == "mock"
        assert report["coverage"]["missing_ranges"] == []
        assert report["comparison"]["status"] == "incomplete"
        assert report["comparison"]["delta_pct"] is None
        facts = report["facts"]
        assert [row["paid_units"] for row in facts["daily"]] == [92, 91, 90, 89, 88, 92, 91]
        assert facts["paid_units"] == sum(product["paid_units"] for product in facts["products"]) == 633
        products = {product["title"]: product for product in facts["products"]}
        assert len(products) == 10
        assert sum(len(product["skus"]) for product in products.values()) == 32
        assert products["鱿鱼条"]["flavors"] == [{"value": "原味", "paid_units": 42}, {"value": "香辣", "paid_units": 45}]
        assert products["干裙带菜"]["weights"][-1] == {"value": "120g", "size": "最大规格", "paid_units": 22}
        assert products["淡干小海米"]["weights"][1]["size"] == "中间规格"
        assert products["鳕鱼片"]["weights"][1] == {"value": "250g", "size": "中间规格", "paid_units": 0}
        assert "| 鱿鱼条 | 口味 | 原味 | — | 42 |" in report["markdown"]
        assert (await web.post(PREFIX + action, json={}, headers={"x-test-user": "bob"})).json()["code"] == "NOT_FOUND"

        for offset in range(7, 14):
            synchronize(sales.repository, sales.source, "alice", end - timedelta(days=offset), clock[0])
        compared = (await web.post(PREFIX + action, json={})).json()["comparison"]
        assert (compared["paid_units"], compared["delta_units"], compared["delta_pct"]) == (627, 6, 0.96)

    state = await compiled.ainvoke({"messages": [message]}, context={"user_id": "alice"})
    agent = json.loads(state["messages"][-1].content)
    for key in ("status", "source", "timezone", "metric_version", "period", "coverage", "scope"):
        assert agent[key] == report[key]
    assert agent["summary"] == {
        "paid_units": 633,
        "daily": facts["daily"],
        "product_count": len(facts["products"]),
        "products": [{key: product[key] for key in ("product_id", "title", "paid_units")} for product in facts["products"]],
    }
    assert agent["comparison"] == compared
    assert "sections" not in agent and "商品销量周报" in agent["markdown"]
    assert agent["report_url"].startswith(report["report_url"] + "&report_id=")


@pytest.mark.asyncio
async def test_weekly_report_filters_single_and_multiple_products(integration):
    from deerflow_extension_doudian.sync import synchronize

    app, extensions, clock = integration
    ((_, worker),) = extensions.services
    sales = worker.sales
    end = date.fromisoformat(YESTERDAY)
    action = "get_weekly_sales_report"
    cod, squid = REQUEST["product_ids"][0], "9000000000000000001"
    selected = [cod, squid]
    scoped_request = {"product_ids": [cod, squid, cod], "end_date": YESTERDAY}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test", headers={"x-test-user": "alice"}) as web:
        await web.post(PREFIX + "check_connection", json={})
        missing = (await web.post(PREFIX + action, json=scoped_request)).json()
        assert missing["status"] == "incomplete" and missing["facts"] is None
        assert [product["product_id"] for product in missing["scope"]["products"]] == selected
        assert any(section.get("rows") == [["鳕鱼片", cod], ["鱿鱼条", squid]] for section in missing["sections"])
        for product_ids, code in (
            ([], "INVALID_ARGUMENT"),
            (cod, "INVALID_ARGUMENT"),
            ([9000000000000000001], "INVALID_ARGUMENT"),
            ([" "], "INVALID_ARGUMENT"),
            ([str(item) for item in range(21)], "INVALID_ARGUMENT"),
            ([cod, "unknown"], "UNKNOWN_PRODUCT"),
        ):
            invalid = (await web.post(PREFIX + action, json={"product_ids": product_ids})).json()
            assert invalid["code"] == code
            assert "facts" not in invalid and "report_url" not in invalid

        for offset in range(1, 7):
            synchronize(sales.repository, sales.source, "alice", end - timedelta(days=offset), clock[0])
        no_prior = (await web.post(PREFIX + action, json=scoped_request)).json()
        assert no_prior["facts"]["paid_units"] == 108
        assert no_prior["comparison"]["status"] == "incomplete" and no_prior["comparison"]["delta_pct"] is None

        for offset in range(7, 14):
            synchronize(sales.repository, sales.source, "alice", end - timedelta(days=offset), clock[0])
        single = (await web.post(PREFIX + action, json={"product_ids": [cod]})).json()
        assert single["facts"]["paid_units"] == single["comparison"]["paid_units"] == 21
        assert [row["paid_units"] for row in single["facts"]["daily"]] == [3] * 7
        assert [product["product_id"] for product in single["facts"]["products"]] == [cod]
        assert any(sku["paid_units"] == 0 for sku in single["facts"]["products"][0]["skus"])

        report = (await web.post(PREFIX + action, json=scoped_request)).json()
        assert report["scope"] == missing["scope"]
        assert report["facts"]["paid_units"] == sum(row["paid_units"] for row in report["facts"]["daily"]) == 108
        assert {product["product_id"]: product["paid_units"] for product in report["facts"]["products"]} == {cod: 21, squid: 87}
        prior = report["comparison"]
        assert (prior["paid_units"], prior["delta_units"], prior["delta_pct"]) == (102, 6, 5.88)
        assert report["report_url"] == f"/workspace/extensions/doudian/overview?weekly={YESTERDAY}&product_id={cod}&product_id={squid}"
        assert "淡干小海米" not in report["markdown"]
        assert (await web.post(PREFIX + action, json=scoped_request, headers={"x-test-user": "bob"})).json()["code"] == "NOT_FOUND"

    graph = StateGraph(MessagesState)
    graph.add_node("tools", ToolNode(build_plugin_tools(extensions)))
    graph.add_edge(START, "tools")
    graph.add_edge("tools", END)
    message = AIMessage(content="", tool_calls=[{"id": "report", "name": plugin_tool_name("doudian", "get_sales_report"), "args": {"period": "week", **scoped_request}}])
    state = await graph.compile().ainvoke({"messages": [message]}, context={"user_id": "alice"})
    agent = json.loads(state["messages"][-1].content)
    assert agent["scope"] == report["scope"]
    assert agent["report_url"].startswith(report["report_url"] + "&report_id=")
    assert agent["summary"]["paid_units"] == 108
    assert {product["product_id"]: product["paid_units"] for product in agent["summary"]["products"]} == {cod: 21, squid: 87}
    assert agent["comparison"] == prior


def test_weekly_report_resyncs_legacy_spec_metadata_without_changing_paid_units(integration):
    from deerflow_extension_doudian.repository import Repository
    from deerflow_extension_doudian.schema import WeeklyReportRequest
    from deerflow_extension_doudian.sync import synchronize

    _, extensions, clock = integration
    ((_, worker),) = extensions.services
    sales = worker.sales
    end = date.fromisoformat(YESTERDAY)
    week = [end - timedelta(days=offset) for offset in range(7)]

    for day in week:
        synchronize(sales.repository, sales.source, "alice", day, clock[0])
    with sales.repository.transaction(write=True) as db:
        db.execute("DROP TABLE order_line_spec")
    sales.repository = Repository(sales.repository.path, sales.source.source)

    request = WeeklyReportRequest()
    before = sales.get_weekly_sales_report("alice", request)
    assert before["facts"]["paid_units"] == 633
    assert all(not item["weights"] and not item["flavors"] for item in before["facts"]["products"])
    for day in week:
        synchronize(sales.repository, sales.source, "alice", day, clock[0])
    after = sales.get_weekly_sales_report("alice", request)
    assert after["facts"]["daily"] == before["facts"]["daily"]
    assert sum(bool(product["weights"]) for product in after["facts"]["products"]) == 9


@pytest.mark.asyncio
async def test_incomplete_dates_and_expired_result(integration):
    app, _, clock = integration
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        headers={"x-test-user": "alice"},
    ) as web:
        await web.post(PREFIX + "check_connection", json={})
        for start, end, code in (
            ("2026-11-24", YESTERDAY, "DATA_INCOMPLETE"),
            (YESTERDAY, "2026-11-26", "DATE_NOT_COMPLETE"),
            (YESTERDAY, "2026-11-27", "INVALID_DATE_RANGE"),
        ):
            result = (
                await web.post(
                    PREFIX + "analyze_sales",
                    json={**REQUEST, "start_date": start, "end_date": end},
                )
            ).json()
            assert result["code"] == code
            assert "totals" not in result
        result = (
            await web.post(
                PREFIX + "analyze_sales",
                json={**REQUEST, "comparison": "previous_equal_period"},
            )
        ).json()
        assert result["totals"]["paid_units"] == 3
        assert result["comparison"]["status"] == "incomplete"
        assert result["comparison"]["paid_units"] is None
        clock[0] = clock[0].replace(day=27)
        expired = (await web.post(PREFIX + "get_analysis_result", json={"result_id": result["result_id"]})).json()
        assert expired["code"] == "RESULT_EXPIRED"
        assert expired["next_action"] == "rerun_query"


def test_incomplete_order_page_preserves_only_the_verified_business_day(integration, monkeypatch):
    _, extensions, clock = integration
    ((_, worker),) = extensions.services
    sales = worker.sales
    sales.check_connection("alice", None)
    clock[0] = clock[0].replace(day=27)
    request = sales.source.request

    def truncated_orders(method, params):
        response = request(method, params)
        if method == "order.searchList" and params["page"] == 1:
            response["data"]["shop_order_list"].pop()
        return response

    monkeypatch.setattr(sales.source, "request", truncated_orders)
    from deerflow_extension_doudian.schema import SalesError

    with pytest.raises(SalesError) as failure:
        sales.refresh_connection()
    assert failure.value.code == "DATA_INCOMPLETE"
    connection = sales.get_connection("alice", None)
    assert [item["day"] for item in connection["coverage"]] == [YESTERDAY]
    monkeypatch.setattr(sales.source, "request", request)
    sales.refresh_connection()
    connection = sales.get_connection("alice", None)
    assert [item["day"] for item in connection["coverage"]] == ["2026-11-26", YESTERDAY]


def test_mock_uses_doudian_wire_fields_and_parent_order_pagination(integration, monkeypatch):
    _, extensions, clock = integration
    ((_, worker),) = extensions.services
    sales = worker.sales
    request = sales.source.request
    calls = []

    def record(method, params):
        response = request(method, params)
        calls.append((method, params, response))
        return response

    monkeypatch.setattr(sales.source, "request", record)
    sales.check_connection("alice", None)
    product_pages = [params["page"] for method, params, _ in calls if method == "product.listV2"]
    assert product_pages == [1, 2, 3]
    sku_calls = [(params, response["data"]["data"]) for method, params, response in calls if method == "sku.list"]
    assert len(sku_calls) == 10
    assert all(len(skus) in (3, 4) and all(sku["product_id"] == params["product_id"] for sku in skus) for params, skus in sku_calls)
    order_pages = [(params, response["data"]) for method, params, response in calls if method == "order.searchList"]
    assert [params["page"] for params, _ in order_pages] == [0, 1, 2]
    assert order_pages[0][0] == {
        "update_time_start": int(clock[0].replace(day=25, hour=0).timestamp()),
        "update_time_end": int(clock[0].timestamp()),
        "order_by": "update_time",
        "order_asc": True,
        "page": 0,
        "size": 4,
    }
    parents = [order for _, page in order_pages for order in page["shop_order_list"]]
    lines = [line for order in parents for line in order["sku_order_list"]]
    assert len(parents) == 12 and all(page["total"] == 12 for _, page in order_pages)
    assert len(lines) == 33
    assert sum(line["pay_time"] == 0 for line in lines) == 2
    with sales.repository.transaction() as db:
        assert db.execute("SELECT COUNT(*) FROM order_line").fetchone()[0] == 33
        assert db.execute("SELECT COUNT(*) FROM order_line WHERE paid_at IS NULL").fetchone()[0] == 2
        assert {row["id"] for row in db.execute("SELECT id FROM order_line WHERE product_id=?", ("mock-cod-fillet",))} == {
            f"{YESTERDAY}-one",
            f"{YESTERDAY}-two",
            f"{YESTERDAY}-unpaid",
        }


@pytest.mark.asyncio
async def test_order_shipping_uses_doudian_wire_and_shared_tool(integration, monkeypatch):
    app, extensions, _ = integration
    ((_, worker),) = extensions.services
    request = worker.sales.source.request
    calls = []

    def record(method, params):
        response = request(method, params)
        calls.append((method, params, response))
        return response

    monkeypatch.setattr(worker.sales.source, "request", record)
    shipped_id = "9120261125000000003"
    detail_args = {"order_id": shipped_id}
    pending_args = {"order_status": 2, "start_date": YESTERDAY, "end_date": YESTERDAY, "page_size": 1}
    action = PREFIX + "query_order_shipping"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test", headers={"x-test-user": "alice"}) as web:
        assert (await web.post(action, json=detail_args)).json()["code"] == "NOT_CONNECTED"
        assert (await web.post(action, json=detail_args, headers={"x-test-user": "bob"})).json()["code"] == "NOT_FOUND"
        assert not calls
        assert (await web.post(PREFIX + "check_connection", json={})).json()["status"] == "connected"
        calls.clear()

        page = (await web.post(action, json=pending_args)).json()
        assert page["source"] == "mock" and page["next_page"] == 1 and page["total"] > 1
        assert page["items"][0]["order_status"] == 2
        assert "packages" not in page["items"][0]
        assert len(calls) == 1
        method, params, response = calls[0]
        assert method == "order.searchList"
        assert params["combine_status"] == [{"order_status": "2"}]
        assert response["data"]["shop_order_list"][0]["order_status"] == 2
        second = (await web.post(action, json={**pending_args, "page": page["next_page"]})).json()
        assert second["items"][0]["order_id"] != page["items"][0]["order_id"]

        detail = (await web.post(action, json=detail_args)).json()
        method, params, response = calls[-1]
        assert (method, params) == ("order.orderDetail", {"shop_order_id": shipped_id})
        wire = response["data"]["shop_order_detail"]
        assert detail["source"] == "mock" and detail["order_status"] == wire["order_status"] == 3
        assert detail["order_status_label"] == "已发货"
        assert len(detail["packages"]) == 2
        for package, raw_package in zip(detail["packages"], wire["logistics_info"], strict=True):
            assert package["delivery_id"] == raw_package["delivery_id"]
            assert package["company"] == raw_package["company"]
            assert package["tracking_no"] == raw_package["tracking_no"]
            assert datetime.fromisoformat(package["shipped_at"]).timestamp() == raw_package["ship_time"]
            assert package["items"][0]["quantity"] == raw_package["product_info"][0]["product_count"]
        assert {item["sku_order_id"] for package in detail["packages"] for item in package["items"]} == {line["order_id"] for line in wire["sku_order_list"]}

        for suffix, status, label, package_count in [(0, 2, "待发货", 0), (1, 1, "待确认/待支付", 0), (2, 101, "部分发货", 1), (4, 5, "已完成", 1), (11, 4, "已取消", 0)]:
            order = (await web.post(action, json={"order_id": f"9120261125{suffix:09d}"})).json()
            assert (order["order_status"], order["order_status_label"], len(order["packages"])) == (status, label, package_count)
        missing = (await web.post(action, json={"order_id": "9120261125999999999"})).json()
        assert missing["code"] == "ORDER_NOT_FOUND"
        for payload in (
            {"order_id": int(shipped_id)},
            {**detail_args, "order_status": 2},
            {"order_status": True},
            {"start_date": "2026-11-26", "end_date": YESTERDAY},
        ):
            assert (await web.post(action, json=payload)).json()["code"] == "INVALID_ARGUMENT"

        def malformed_detail(method, params):
            response = request(method, params)
            del response["data"]["shop_order_detail"]["order_status"]
            return response

        with monkeypatch.context() as changed:
            changed.setattr(worker.sales.source, "request", malformed_detail)
            assert (await web.post(action, json=detail_args)).json()["code"] == "DATA_INCOMPLETE"

    graph = StateGraph(MessagesState)
    graph.add_node("tools", ToolNode(build_plugin_tools(extensions)))
    graph.add_edge(START, "tools")
    graph.add_edge("tools", END)
    message = AIMessage(content="", tool_calls=[{"id": "shipping", "name": plugin_tool_name("doudian", "query_order_shipping"), "args": detail_args}])
    state = await graph.compile().ainvoke({"messages": [message]}, context={"user_id": "alice"})
    assert json.loads(state["messages"][-1].content) == detail


@pytest.mark.asyncio
async def test_chat_draft_to_native_schedule_report_and_feishu_delivery(integration, tmp_path, monkeypatch):
    import asyncio
    from datetime import UTC, timedelta
    from unittest.mock import AsyncMock

    from sqlalchemy import select
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from app.gateway import scheduled_task_access
    from app.gateway.authz import AuthContext
    from app.gateway.routers import scheduled_tasks
    from app.scheduler.extension_tasks import BUSINESS_EVENT
    from app.scheduler.notification_delivery import NotificationDeliveryWorker
    from app.scheduler.service import ScheduledTaskService
    from deerflow.agents.interaction_policy import (
        RunInteractionMode,
        RunInteractionPolicy,
    )
    from deerflow.config.app_config import AppConfig
    from deerflow.persistence.base import Base
    from deerflow.persistence.channel_connections.model import ChannelConnectionRow
    from deerflow.persistence.channel_connections.sql import ChannelConnectionRepository
    from deerflow.persistence.notification_deliveries.model import (
        NotificationDeliveryRow,
    )
    from deerflow.persistence.notification_deliveries.sql import (
        NotificationDeliveryRepository,
    )
    from deerflow.persistence.run.model import RunRow
    from deerflow.persistence.scheduled_task_runs import ScheduledTaskRunRepository
    from deerflow.persistence.scheduled_task_runs.model import ScheduledTaskRunRow
    from deerflow.persistence.scheduled_tasks import ScheduledTaskRepository
    from deerflow.persistence.scheduled_tasks.model import (
        ScheduledTaskDraftRow,
        ScheduledTaskRow,
    )
    from deerflow.scheduler.runtime import SCHEDULER_CAPABILITY_CONTEXT_KEY

    app, extensions, clock = integration
    due_local = (datetime.now(UTC) + timedelta(minutes=2)).astimezone(clock[0].tzinfo).replace(second=0, microsecond=0)
    if due_local.hour == 0 and due_local.minute < 11:
        due_local = due_local.replace(minute=11)
    clock[0] = due_local + timedelta(seconds=3)
    expected_day = (due_local.date() - timedelta(days=1)).isoformat()
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'host.sqlite'}")
    sf = async_sessionmaker(engine, expire_on_commit=False)
    tasks, runs = ScheduledTaskRepository(sf), ScheduledTaskRunRepository(sf)
    connections, outbox = (
        ChannelConnectionRepository(sf),
        NotificationDeliveryRepository(sf),
    )

    async def never_launch_agent(**kwargs):
        pytest.fail("The deterministic report step must not depend on a model")

    service = ScheduledTaskService(
        task_repo=tasks,
        task_run_repo=runs,
        launch_run=never_launch_agent,
        poll_interval_seconds=60,
        lease_seconds=60,
        max_concurrent_runs=3,
        connection_repo=connections,
        notification_repo=outbox,
        extensions=extensions,
    )
    config = AppConfig.model_validate(
        {
            "sandbox": {"use": "deerflow.sandbox.local:LocalSandboxProvider"},
            "scheduler": {"enabled": True, "tool_enabled": True},
        }
    )
    owner = SimpleNamespace(id="alice", token_version=0, system_role="user", needs_setup=False)
    permissions = ["threads:read", "threads:write", "runs:create"]
    threads = SimpleNamespace(
        get=AsyncMock(return_value={"user_id": "alice"}),
        check_access=AsyncMock(return_value=True),
    )
    app.state.scheduled_task_repo = tasks
    app.state.scheduled_task_run_repo = runs
    app.state.scheduled_task_service = service
    app.state.thread_store = threads
    app.include_router(scheduled_tasks.router)
    monkeypatch.setattr(scheduled_tasks, "get_config", lambda: config)
    monkeypatch.setattr(scheduled_task_access, "get_config", lambda: config)
    monkeypatch.setattr(
        scheduled_task_access,
        "get_local_provider",
        lambda: SimpleNamespace(get_user=AsyncMock(return_value=owner)),
    )
    monkeypatch.setattr(
        scheduled_task_access,
        "resolve_route_permissions",
        AsyncMock(return_value=permissions),
    )

    @app.middleware("http")
    async def identity(request, call_next):
        user_id = request.headers.get("x-test-user")
        user = owner if user_id == "alice" else SimpleNamespace(id=user_id, system_role="user")
        request.state.user = user
        request.state.auth = AuthContext(user=user, permissions=permissions)
        request.state.auth_source = request.headers.get("x-test-source", "session")
        return await call_next(request)

    try:
        async with engine.begin() as db:
            await db.run_sync(
                lambda conn: Base.metadata.create_all(
                    conn,
                    tables=[
                        ScheduledTaskRow.__table__,
                        ScheduledTaskDraftRow.__table__,
                        ScheduledTaskRunRow.__table__,
                        RunRow.__table__,
                        ChannelConnectionRow.__table__,
                        NotificationDeliveryRow.__table__,
                    ],
                )
            )
        async with sf.begin() as db:
            db.add(
                ChannelConnectionRow(
                    id="feishu-binding",
                    provider="feishu",
                    owner_user_id="alice",
                    external_account_id="private-open-id",
                    workspace_id="sample-p2p",
                    status="connected",
                    metadata_json={"chat_type": "p2p"},
                )
            )
        await service.start()
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
            headers={"x-test-user": "alice"},
        ) as client:
            connected = (await client.post(PREFIX + "check_connection", json={})).json()
            assert connected["coverage"][0]["day"] == expected_day
            fake_request = SimpleNamespace(
                app=app,
                state=SimpleNamespace(
                    auth_source="session",
                    user=owner,
                    auth=AuthContext(user=owner, permissions=permissions),
                ),
            )
            capability = await scheduled_task_access.prepare_scheduler_capability(
                fake_request,
                user=owner,
                thread_id="origin-thread",
                run_id="interactive-run",
                assistant_id="lead_agent",
                original_user_text="为鳕鱼片创建 SKU 日报",
                interaction_policy=RunInteractionPolicy(RunInteractionMode.INTERACTIVE),
            )
            assert capability is not None
            graph = StateGraph(MessagesState)
            graph.add_node("tools", ToolNode(build_plugin_tools(extensions)))
            graph.add_edge(START, "tools")
            graph.add_edge("tools", END)
            agent = graph.compile()
            message = AIMessage(
                content="",
                tool_calls=[
                    {
                        "id": "prepare",
                        "name": plugin_tool_name("doudian", "create_sales_report_schedule"),
                        "args": {
                            "product_id": "mock-cod-fillet",
                            "daily_time": due_local.strftime("%H:%M"),
                        },
                    }
                ],
            )
            context = {"user_id": "alice", SCHEDULER_CAPABILITY_CONTEXT_KEY: capability}
            without_grant = await agent.ainvoke({"messages": [message]}, context={"user_id": "alice"})
            assert without_grant["messages"][-1].artifact is None
            draft_result = await agent.ainvoke({"messages": [message]}, context=context)
            draft_id = draft_result["messages"][-1].artifact["scheduled_extension_draft"]["id"]
            again = await agent.ainvoke({"messages": [message]}, context=context)
            assert again["messages"][-1].artifact["scheduled_extension_draft"]["id"] == draft_id
            url = f"/api/scheduled-tasks/drafts/{draft_id}"
            preview = (await client.get(url)).json()
            assert preview["delivery"] == "feishu_private" and preview["task_id"] is None
            assert preview["assistant_id"] == "lead_agent"
            assert (await client.get("/api/scheduled-tasks")).json() == []
            assert (await client.get(url, headers={"x-test-user": "bob"})).status_code == 404
            assert (
                await client.post(
                    url + "/confirm",
                    json={"version": 1},
                    headers={"x-test-source": "pat"},
                )
            ).status_code == 401
            confirmed = await asyncio.gather(*[client.post(url + "/confirm", json={"version": 1}) for _ in range(2)])
            assert [response.status_code for response in confirmed] == [200, 200], [response.text for response in confirmed]
            task = confirmed[0].json()
            assert confirmed[1].json()["id"] == task["id"]
            assert len((await client.get("/api/scheduled-tasks")).json()) == 1
            assert task["extension_type"] == "sku_daily_report"
            assert "extension_task" not in task
            denied = await client.patch(f"/api/scheduled-tasks/{task['id']}", json={"product_id": "wrong"})
            assert denied.status_code == 422
            next_at = datetime.fromisoformat(task["next_run_at"])
            assert next_at == due_local
            await service.run_once(now=next_at - timedelta(seconds=1))
            history_url = f"/api/scheduled-tasks/{task['id']}/runs"
            assert (await client.get(history_url)).json() == []
            fired = next_at + timedelta(seconds=3)
            await service.run_once(now=fired)
            await service.run_once(now=fired + timedelta(seconds=1))
            history = (await client.get(history_url)).json()
            assert len(history) == 1, history
            run = history[0]
            assert run["status"] == "success", run
            assert run["business_date"] == expected_day
            assert datetime.fromisoformat(run["planned_at"]) == next_at
            assert run["report"]["id"] == run["id"]
            assert run["report"]["paid_units"] == 3
            assert run["report"]["rows"] == [
                ["100g", "2"],
                ["250g", "0"],
                ["500g", "1"],
            ]
            assert run["delivery"] == "pending"
            assert (await client.get(history_url, headers={"x-test-user": "bob"})).status_code == 404
            channel = SimpleNamespace(is_running=True, send_notification_for_owner=AsyncMock())
            delivery = NotificationDeliveryWorker(
                delivery_repo=outbox,
                resolve_channel=lambda provider: channel if provider == "feishu" else None,
                resolve_connections=connections.list_connections,
                resolve_notification_preferences=lambda owner: {"feishu": True},
            )
            await delivery.run_once(now=fired + timedelta(seconds=5))
            await delivery.run_once(now=fired + timedelta(seconds=6))
            channel.send_notification_for_owner.assert_awaited_once()
            detail = channel.send_notification_for_owner.await_args.kwargs
            assert detail["target"] == "private-open-id" and detail["owner_user_id"] == "alice"
            for value in (
                expected_day,
                run["report"]["synced_through"],
                "250g：0 件",
                "支付件数：3",
                "模拟数据",
            ):
                assert value in detail["text_markdown"]
            assert (await client.get(history_url)).json()[0]["delivery"] == "sent"
            native = await tasks.get(task["id"], user_id="alice")
            clock[0] += timedelta(seconds=10)
            trial = await service.dispatch_task(native, now=fired + timedelta(seconds=10), trigger="manual")
            assert trial["outcome"] == "completed" and trial["error"] is None
            after_trial = (await client.get(history_url)).json()
            trial_row = next(item for item in after_trial if item["trigger"] == "manual")
            original = next(item for item in after_trial if item["id"] == run["id"])
            assert trial_row["report"]["paid_units"] == 3 and trial_row["delivery"] is None
            assert original["report"] == run["report"]
            assert (await tasks.get(task["id"], user_id="alice"))["next_run_at"] == native["next_run_at"]
            clock[0] = (clock[0] + timedelta(days=2)).replace(hour=0, minute=5, second=0, microsecond=0)

            class TrialClock(datetime):
                @classmethod
                def now(cls, tz=None):
                    return clock[0].astimezone(tz)

            monkeypatch.setattr(scheduled_tasks, "datetime", TrialClock)
            failed_trial = await client.post(f"/api/scheduled-tasks/{task['id']}/trigger")
            assert failed_trial.status_code == 502
            assert failed_trial.json()["detail"]["code"] == "trigger_failed"
            history_after_failure = (await client.get(history_url)).json()
            failed_row = next(item for item in history_after_failure if item["status"] == "failed")
            assert failed_row["error"] == "DATA_INCOMPLETE"
            assert "report" not in failed_row
            async with sf() as db:
                deliveries = (await db.scalars(select(NotificationDeliveryRow))).all()
                assert len(deliveries) == 1 and deliveries[0].event == BUSINESS_EVENT
    finally:
        await service.stop()
        await engine.dispose()
