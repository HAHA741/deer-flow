import json

from deerflow_extension_api.plugins import (
    ModelTool,
    PluginTextDownload,
    PluginToolResult,
)

from .actions import (
    GROUP_READ_ACTIONS,
    ORDER_SHIPPING_ACTION,
    REQUESTS,
    SALES_REPORT_ACTION,
)

_DESCRIPTIONS = {
    ORDER_SHIPPING_ACTION: (
        "查询抖店订单状态和已发包裹。已知抖店父订单号时只传 order_id 字符串，一次返回订单状态和全部包裹的快递公司、运单号、发货时间及包裹内商品。"
        "按状态列订单时省略 order_id，待发货用 order_status=2，部分发货用 101。按北京时间订单更新时间筛选。列表返回一页，需要下一页时保留日期和筛选条件。"
        "按返回的订单状态回答，包裹列表为空时说明未返回包裹记录。truncated=true 时说明已到分页上限，可缩小日期范围。"
        "此工具提供店铺发货记录。遇到实时揽收、运输或签收轨迹请求，说明当前无法查询实时轨迹。source=mock 时明确标注模拟数据。"
    ),
    SALES_REPORT_ACTION: (
        "立即生成商品销量报表。日报传 day，周报传 week，月报传 month，年报传 year。"
        "默认按北京时间统计昨天、最近七个完整自然日、上一自然月或上一自然年。"
        "全店或所有商品省略 product_ids，后端一次返回全部商品和支付件数。"
        "只有用户指定具体商品且尚无确认的 ID 时才用 search_products 查找；要求规格明细时传 include_skus=true。"
        "每个报表只调用一次。直接用返回的 markdown 作为正文，保留其中的链接。"
        "飞书附件由工具自动提供，直接回复报表正文即可。"
        "若覆盖不全或返回错误，直接说明结果。"
        "创建每天自动发送的定时任务使用 create_sales_report_schedule。"
    ),
    "search_products": "查询当前店铺的商品候选。请让用户确认同名商品，使用商品 ID 进行后续销量查询。",
    "analyze_sales": (
        "按北京时间查询完整自然日的支付件数、分商品或 SKU、自定义区间和环比。生成报表用 get_sales_report。"
        "普通指定商品查询优先用已确认的商品 ID，缺少时先查商品。"
        "最近一个月按最近 30 个完整自然日，上个月按上一自然月。"
        "只使用后端统计事实，注明支付日期、口径和来源，source=mock 时明确说明模拟数据。"
        "数据不完整时说明覆盖缺口，不能猜测件数。"
        "结果成功时注明北京时间统计范围，提供 Markdown 链接 [查看统计明细](/workspace/extensions/doudian/overview?result=返回的result_id)。"
        "沿用已确认的商品和日期。数据不完整时指出缺失日期。数据明细页的同步操作只覆盖北京时间昨天。"
        "如果查到多个同名商品，使用 ask_clarification 让用户从含商品名称和编号的候选项中选一个。"
        "用户只看指定规格时，使用返回的 SKU 统计筛选展示，明确区分该规格与商品总数。"
    ),
    "get_analysis_status": "查看当前用户的补数查询任务状态。只使用已返回的任务 ID。",
}


def model_tools(sales):
    report_handler = sales.handler(SALES_REPORT_ACTION)

    async def report_with_download(payload, context):
        report = await report_handler(payload, context)
        download = None
        if context.channel_name == "feishu" and report.get("markdown"):
            title = report["markdown"].splitlines()[0].removeprefix("# ")
            download = PluginTextDownload(
                f"{title}-{report['period']['end_date']}.md", report["markdown"]
            )
        return PluginToolResult(
            json.dumps(report, ensure_ascii=False, allow_nan=False), download=download
        )

    return tuple(
        ModelTool(
            name,
            description,
            REQUESTS[name].model_json_schema(),
            report_with_download
            if name == SALES_REPORT_ACTION
            else sales.handler(name),
            open_group_read_only=sales.allow_feishu_group_reads
            and name in GROUP_READ_ACTIONS,
            response_format="content_and_artifact"
            if name == SALES_REPORT_ACTION
            else "content",
        )
        for name, description in _DESCRIPTIONS.items()
    )
