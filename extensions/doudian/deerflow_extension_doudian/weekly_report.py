import json
import re
from collections import Counter, defaultdict
from datetime import date, timedelta
from decimal import Decimal
from html import escape
from urllib.parse import urlencode
from uuid import uuid4

from .analysis import coverage, days, month_end, paid_date_bounds
from .schema import METRIC_VERSION, Comparison, DateRange, SalesError

OVERVIEW = "/workspace/extensions/doudian/overview"
_DAY = timedelta(days=1)
_WEIGHT = re.compile(r"([0-9]+(?:\.[0-9]+)?)\s*(kg|g|千克|克)", re.IGNORECASE)


def report_end_date(request, now):
    end = request.end_date or now.date() - _DAY
    if end == now.date():
        raise SalesError("DATE_NOT_COMPLETE", "周报结束日期最晚为北京时间昨天")
    if end > now.date() or end.year < 1900:
        raise SalesError("INVALID_DATE_RANGE", "请选择有效的周报结束日期")
    return end


def _grams(value):
    match = _WEIGHT.fullmatch(value)
    if match is None:
        return None
    amount = Decimal(match[1])
    return amount * (1000 if match[2].lower() in {"kg", "千克"} else 1) if amount > 0 else None


def _group_dimension(skus, observed, name, normalize):
    groups = Counter()
    for sku in skus:
        signatures = observed[sku["sku_id"]]
        if len(signatures) != 1:
            return {}
        values = [normalize(value) for key, value in next(iter(signatures)) if key == name and value]
        if len(values) != 1 or values[0] is None:
            return {}
        groups[values[0]] += sku["paid_units"]
    return groups


def _product_filter(column, product_ids):
    if not product_ids:
        return ""
    placeholders = ",".join("?" for _ in product_ids)
    return f" AND {column} IN ({placeholders})"


def _scope(db, binding_id, product_ids):
    if not product_ids:
        return {"type": "all", "products": []}
    selected = _product_filter("id", product_ids)
    titles = dict(db.execute(f"SELECT id,title FROM product WHERE binding_id=?{selected}", (binding_id, *product_ids)))
    if len(titles) != len(product_ids):
        raise SalesError("UNKNOWN_PRODUCT", "所选商品中有商品不在当前店铺，请重新选择")
    return {"type": "products", "products": [{"product_id": product_id, "title": titles[product_id]} for product_id in product_ids]}


def _facts(db, binding_id, start, end, product_ids):
    catalog = defaultdict(dict)
    titles = {}
    products_filter = _product_filter("p.id", product_ids)
    for row in db.execute(
        f"""SELECT p.id,p.title,s.id AS sku_id,s.label FROM product p
           LEFT JOIN sku s ON s.binding_id=p.binding_id AND s.product_id=p.id
           WHERE p.binding_id=?{products_filter} ORDER BY p.id,s.id""",
        (binding_id, *product_ids),
    ):
        titles[row["id"]] = row["title"]
        if row["sku_id"] is not None:
            catalog[row["id"]][row["sku_id"]] = row["label"]

    daily, units = Counter(), Counter()
    observed = defaultdict(lambda: defaultdict(set))
    bounds = paid_date_bounds(start, end)
    orders_filter = _product_filter("l.product_id", product_ids)
    for row in db.execute(
        f"""SELECT l.product_id,l.sku_id,l.sku_label,l.paid_at,l.quantity,s.specs
           FROM order_line l LEFT JOIN order_line_spec s
             ON s.binding_id=l.binding_id AND s.line_id=l.id AND s.updated_at=l.updated_at
           WHERE l.binding_id=?{orders_filter} AND (
               (l.paid_at>=? AND l.paid_at<?) OR
               (l.paid_at IS NULL AND l.updated_at>=? AND l.updated_at<?)
           ) ORDER BY l.updated_at,l.id""",
        (binding_id, *product_ids, *bounds, *bounds),
    ):
        product_id, sku_id = row["product_id"], row["sku_id"]
        if row["paid_at"] is not None:
            catalog[product_id].setdefault(sku_id, row["sku_label"])
            units[product_id, sku_id] += row["quantity"]
            daily[row["paid_at"][:10]] += row["quantity"]
        if row["paid_at"] is not None or sku_id in catalog[product_id]:
            observed[product_id][sku_id].add(tuple(map(tuple, json.loads(row["specs"] or "[]"))))

    products = []
    for product_id, title in titles.items():
        skus = [{"sku_id": sku_id, "label": label, "paid_units": units[product_id, sku_id]} for sku_id, label in catalog[product_id].items()]
        skus.sort(key=lambda sku: (-sku["paid_units"], sku["sku_id"]))
        specs = observed[product_id]
        flavors = _group_dimension(skus, specs, "口味", str)
        weights = _group_dimension(skus, specs, "净重", _grams)
        grams = sorted(weights)
        products.append(
            {
                "product_id": product_id,
                "title": title,
                "paid_units": sum(sku["paid_units"] for sku in skus),
                "skus": skus,
                "flavors": [{"value": flavor, "paid_units": flavors[flavor]} for flavor in sorted(flavors)],
                "weights": [
                    {
                        "value": format(weight.normalize(), "f") + "g",
                        "size": _size(position, len(grams)),
                        "paid_units": weights[weight],
                    }
                    for position, weight in enumerate(grams)
                ],
            }
        )
    return {
        "paid_units": sum(daily.values()),
        "daily": [{"date": day.isoformat(), "paid_units": daily[day.isoformat()]} for day in days(start, end)],
        "products": sorted(
            products,
            key=lambda product: (-product["paid_units"], product["product_id"]),
        ),
    }


def _size(position, count):
    if count == 1:
        return "唯一净重"
    if position == 0:
        return "最小规格"
    if position == count - 1:
        return "最大规格"
    return "中间规格"


def _range_text(period):
    if period.start_date == period.end_date:
        return str(period.start_date)
    return f"{period.start_date} 至 {period.end_date}"


def _missing(current):
    return "、".join(_range_text(interval) for interval in current.missing_ranges)


def _table(title, headings, rows):
    return {"title": title, "columns": headings, "rows": list(rows)}


def _report_sections(period, current, source, scope, facts, comparison):
    selected = scope["products"]
    scope_label = f"所选商品，共 {len(selected)} 个" if selected else "全店商品"
    notes = [
        f"统计周期：{_range_text(period)}（北京时间，含首尾日期）",
        f"数据来源：{'模拟数据' if source == 'mock' else '抖店成交数据'} · 指标：支付件数（{METRIC_VERSION}）",
        f"统计范围：{scope_label}。以订单支付日归属统计周期。",
    ]
    sections = [{"title": "统计口径", "paragraphs": notes}]
    if facts is None:
        notes.append("周报数据不完整，缺少已确认的支付日：" + _missing(current) + "。")
        if selected:
            sections.append(_table("所选商品", ["商品", "商品 ID"], ([item["title"], item["product_id"]] for item in selected)))
        return sections

    notes.append(f"覆盖：{len(facts['daily'])} 个支付日已确认。最早同步截止时间：{current.synced_through}。")
    total_label = "所选商品支付件数" if selected else "全店支付件数"
    notes.append(f"{total_label}：{facts['paid_units']} 件 · 商品数：{len(facts['products'])}。")
    if comparison.status == "complete":
        change = f"环比 {comparison.delta_pct:+.2f}%" if comparison.delta_pct is not None else "上期为 0 件，环比百分比不适用"
        notes.append(f"上期（{_range_text(comparison)}）：{comparison.paid_units} 件，差值 {comparison.delta_units:+d} 件。{change}。")
    else:
        notes.append(f"上期（{_range_text(comparison)}）缺少已确认的支付日：{_missing(comparison.coverage)}。")

    sections.append(
        _table(
            "每日支付件数",
            ["支付日", "件数"],
            ([row["date"], row["paid_units"]] for row in facts["daily"]),
        )
    )
    sections.append(
        _table(
            "商品销量",
            ["商品", "商品 ID", "支付件数"],
            ([product["title"], product["product_id"], product["paid_units"]] for product in facts["products"]),
        )
    )
    sections.append(
        _table(
            "SKU 明细",
            ["商品", "SKU", "支付件数"],
            ([product["title"], sku["label"], sku["paid_units"]] for product in facts["products"] for sku in product["skus"]),
        )
    )
    dimensions = [
        [
            product["title"],
            dimension,
            row["value"],
            row.get("size", "—"),
            row["paid_units"],
        ]
        for product in facts["products"]
        for dimension, key in (("口味", "flavors"), ("净重", "weights"))
        for row in product[key]
    ]
    if dimensions:
        sections.append(
            _table(
                "按规格属性汇总",
                ["商品", "属性", "规格值", "相对净重", "支付件数"],
                dimensions,
            )
        )
    sections.append(
        {
            "title": "规格口径",
            "paragraphs": [
                "同商品、同属性值下的 SKU 合并计算。净重按该商品的已确认规格排序。仅在该商品全部 SKU 的对应属性可核对时提供属性汇总。",
            ],
        }
    )
    return sections


def _markdown_cell(value):
    return re.sub(r"([\\|`*\[\]_])", r"\\\1", escape(" ".join(str(value).splitlines())))


def _markdown(title, sections):
    lines = [f"# {title}"]
    for section in sections:
        lines.extend(("", f"## {section['title']}", ""))
        if "columns" in section:
            for row in (
                section["columns"],
                ["---"] * len(section["columns"]),
                *section["rows"],
            ):
                lines.append("| " + " | ".join(map(_markdown_cell, row)) + " |")
        else:
            lines.extend("- " + paragraph for paragraph in section["paragraphs"])
    return "\n".join(lines) + "\n"


def _report_data(repository, owner, period, previous_period, product_ids):
    start, end = period.start_date, period.end_date
    facts = comparison = None
    with repository.transaction() as db:
        binding = repository.binding(db, owner)
        if binding is None:
            raise SalesError("NOT_CONNECTED", "请先连接店铺")
        binding_id = binding["id"]
        scope = _scope(db, binding_id, product_ids)
        current = coverage(db, binding_id, start, end)
        if current.status == "complete":
            facts = _facts(db, binding_id, start, end, product_ids)
        if facts is not None and previous_period is not None:
            prior_start, prior_end = previous_period
            prior = coverage(db, binding_id, prior_start, prior_end)
            previous_units = delta = rate = None
            if prior.status == "complete":
                orders_filter = _product_filter("product_id", product_ids)
                previous_units = db.execute(
                    f"SELECT COALESCE(SUM(quantity),0) FROM order_line WHERE binding_id=?{orders_filter} AND paid_at>=? AND paid_at<?",
                    (binding_id, *product_ids, *paid_date_bounds(prior_start, prior_end)),
                ).fetchone()[0]
                delta = facts["paid_units"] - previous_units
                rate = round(delta * 100 / previous_units, 2) if previous_units else None
            comparison = Comparison(
                start_date=prior_start,
                end_date=prior_end,
                status=prior.status,
                coverage=prior,
                paid_units=previous_units,
                delta_units=delta,
                delta_pct=rate,
            )
    return binding_id, scope, current, facts, comparison


def _week_url(end, product_ids, report_id=None):
    params = {"weekly": end.isoformat(), "product_id": product_ids}
    if report_id is not None:
        params["report_id"] = report_id
    query = urlencode(params, doseq=True)
    return f"{OVERVIEW}?{query}"


def weekly_report(repository, owner, end, source, *, product_ids=None):
    product_ids = tuple(product_ids or ())
    start = end - timedelta(days=6)
    period = DateRange(start_date=start, end_date=end)
    previous_period = (start - timedelta(days=7), start - _DAY)
    _, scope, current, facts, comparison = _report_data(repository, owner, period, previous_period, product_ids)
    title = "商品销量周报" if product_ids else "店铺销量周报"
    if facts is None:
        title += "（数据不完整）"
    sections = _report_sections(period, current, source, scope, facts, comparison)
    return {
        "status": "ready" if facts is not None else "incomplete",
        "source": source,
        "timezone": "Asia/Shanghai",
        "metric_version": METRIC_VERSION,
        "period": period.model_dump(mode="json"),
        "coverage": current.model_dump(mode="json"),
        "scope": scope,
        "report_url": _week_url(end, product_ids),
        "facts": facts,
        "comparison": comparison.model_dump(mode="json") if comparison is not None else None,
        "title": title,
        "sections": sections,
        "markdown": _markdown(title, sections),
    }


def _report_period(request, today):
    period = request.period
    end = request.end_date
    if end is None:
        if period == "month":
            end = today.replace(day=1) - _DAY
        elif period == "year":
            end = today.replace(month=1, day=1) - _DAY
        else:
            end = today - _DAY
    if end >= today:
        raise SalesError("DATE_NOT_COMPLETE", "请选择已经结束的北京时间统计区间")
    if end.year < 1900:
        raise SalesError("INVALID_DATE_RANGE", "请选择有效的报表日期")
    if period == "month":
        if end != month_end(end):
            raise SalesError("INVALID_DATE_RANGE", "月报结束日期须为该自然月最后一天")
        start = end.replace(day=1)
        prior_end = start - _DAY
        prior_start = prior_end.replace(day=1)
    elif period == "year":
        if (end.month, end.day) != (12, 31):
            raise SalesError("INVALID_DATE_RANGE", "年报结束日期须为该自然年 12 月 31 日")
        start = date(end.year, 1, 1)
        prior_end = start - _DAY
        prior_start = date(prior_end.year, 1, 1)
    else:
        length = 1 if period == "day" else 7
        start = end - timedelta(days=length - 1)
        prior_start, prior_end = start - timedelta(days=length), start - _DAY
    return DateRange(start_date=start, end_date=end), (prior_start, prior_end)


def sales_report(repository, owner, request, source, now, *, link_origin=""):
    period, previous_period = _report_period(request, now.date())
    product_ids = tuple(request.product_ids or ())
    binding_id, scope, current, facts, comparison = _report_data(repository, owner, period, previous_period, product_ids)
    title = {"day": "商品销量日报", "week": "商品销量周报", "month": "商品销量月报", "year": "商品销量年报"}[request.period]
    label = "模拟数据" if source == "mock" else "抖店成交数据"
    paragraphs = [f"北京时间 {_range_text(period)} · {label} · 按支付日统计支付件数。"]
    summary = None
    if facts is None:
        paragraphs.append("数据覆盖不完整，缺少已确认的支付日：" + _missing(current) + "。")
    else:
        products = facts["products"]
        product_keys = ("product_id", "title", "paid_units", "skus") if request.include_skus else ("product_id", "title", "paid_units")
        summary = {
            "paid_units": facts["paid_units"],
            "product_count": len(products),
            "products": [{key: product[key] for key in product_keys} for product in products],
        }
        if request.period in {"day", "week"}:
            summary["daily"] = facts["daily"]
        paragraphs.append(f"共 {len(products)} 个商品，支付 {facts['paid_units']} 件。")
        if comparison.status == "complete":
            change = f"，变化 {comparison.delta_pct:+.2f}%" if comparison.delta_pct is not None else ""
            paragraphs.append(f"上一统计期支付 {comparison.paid_units} 件，差值 {comparison.delta_units:+d} 件{change}。")

    sections = [{"title": "汇总", "paragraphs": paragraphs}]
    if summary is not None:
        product_lines = []
        for product in summary["products"]:
            line = f"{_markdown_cell(product['title'])}：{product['paid_units']} 件"
            if product.get("skus"):
                sizes = "、".join(f"{_markdown_cell(sku['label'])} {sku['paid_units']} 件" for sku in product["skus"])
                line += f"（{sizes}）"
            product_lines.append(line)
        sections.append({"title": "商品销量", "paragraphs": product_lines})

    if request.period == "week":
        sections = _report_sections(period, current, source, scope, facts, comparison)
        if not request.include_skus:
            sections = [section for section in sections if section["title"] not in {"SKU 明细", "按规格属性汇总", "规格口径"}]
    report = {
        "status": "ready" if summary is not None else "incomplete",
        "source": source,
        "timezone": "Asia/Shanghai",
        "metric_version": METRIC_VERSION,
        "period": period.model_dump(mode="json"),
        "coverage": current.model_dump(mode="json"),
        "scope": scope,
        "report_url": None,
        "summary": summary,
        "comparison": comparison.model_dump(mode="json") if comparison is not None else None,
        "markdown": _markdown(title, sections),
    }
    if request.period == "week" and link_origin is not None:
        report_id = uuid4().hex
        report["report_url"] = link_origin + _week_url(period.end_date, product_ids, report_id)
        repository.save_weekly_snapshot(report_id, owner, binding_id, {**report, "title": title, "sections": sections, "facts": facts}, now)
        report["markdown"] += f"\n[查看销量周报]({report['report_url']})\n"
    return report
