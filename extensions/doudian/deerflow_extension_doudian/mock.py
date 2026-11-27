"""Offline Doudian fixtures with synthetic product, SKU and order IDs."""

from datetime import datetime, time, timedelta
from functools import partial
from itertools import product

from .client import DoudianSource
from .schema import SHANGHAI, shanghai_now

CATALOG = (
    ("鳕鱼片", (("净重", ("100g", "250g", "500g")),)),
    ("鱿鱼条", (("口味", ("原味", "香辣")), ("净重", ("100g", "250g")))),
    ("鱿鱼丝", (("净重", ("80g", "150g", "250g")),)),
    ("淡干大海米", (("净重", ("100g", "250g", "500g")),)),
    ("淡干小海米", (("净重", ("100g", "200g", "500g")),)),
    ("威海虾皮", (("净重", ("50g", "100g", "200g")),)),
    ("先生鱼干", (("净重", ("150g", "250g", "500g")),)),
    ("海兔子鱼干", (("净重", ("100g", "200g", "300g", "500g")),)),
    ("干裙带菜", (("净重", ("30g", "60g", "120g")),)),
    ("烤鱼骨", (("口味", ("原味", "香辣", "椒盐")),)),
)
PRODUCT_BASE = 9000000000000000000
SKU_BASE = 1800000000000000
COD_SKUS = {
    SKU_BASE + 1: "sku-100g",
    SKU_BASE + 2: "sku-250g",
    SKU_BASE + 3: "sku-500g",
}
COD_ORDER_KEYS = {"001": "one", "002": "two", "003": "unpaid"}


def _variants(index):
    _, attributes = CATALOG[index]
    names, values = zip(*attributes, strict=True)
    return [tuple(zip(names, variant, strict=True)) for variant in product(*values)]


def _sku_id(index, variant):
    return SKU_BASE + 10 * index + variant + 1


def _success(data):
    return {"code": 10000, "msg": "success", "sub_code": "", "sub_msg": "", "data": data}


def _page(rows, params, *, first_page, list_key):
    page, size = params["page"], params["size"]
    start = (page - first_page) * size
    return _success({"page": page, "size": size, "total": len(rows), list_key: rows[start : start + size]})


def _order_line(day, index, variant, quantity, key, paid, updated):
    return {
        "order_id": f"92{day:%Y%m%d}{key:09d}",
        "create_time": int((updated - timedelta(days=1)).timestamp()),
        "product_id": PRODUCT_BASE + index,
        "sku_id": _sku_id(index, variant),
        "spec": [{"name": name, "value": value} for name, value in _variants(index)[variant]],
        "item_num": quantity,
        "pay_time": int(paid.timestamp()) if paid else 0,
        "update_time": int(updated.timestamp()),
        "order_type": 0,
        "trade_type": 0,
    }


def _orders(day):
    noon = datetime.combine(day, time(12), SHANGHAI)
    paid_cod = [
        _order_line(day, 0, 0, 2, 1, noon, noon),
        _order_line(day, 0, 2, 1, 2, noon, noon + timedelta(hours=1)),
    ]
    unpaid_cod = _order_line(day, 0, 1, 1, 3, None, noon)
    yield paid_cod
    yield [unpaid_cod]
    for index in range(1, len(CATALOG)):
        paid_at = noon + timedelta(minutes=15 * index)
        yield [_order_line(day, index, variant, (day.day + index * 2 + variant) % 5 + 1, index * 10 + variant, paid_at, paid_at) for variant in range(len(_variants(index)))]
    yield [_order_line(day, 1, 0, 1, 200, None, noon)]


def _shop_orders(day):
    statuses = {1: 1, 2: 101, 3: 3, 4: 5, 11: 4}
    for index, lines in enumerate(_orders(day)):
        order_id = f"91{day:%Y%m%d}{index:09d}"
        status = statuses.get(index, 2)
        updated = max(line["update_time"] for line in lines)
        if status in (3, 5, 101):
            updated += 3600
        for offset, line in enumerate(lines):
            line["parent_order_id"] = order_id
            line["order_status"] = (3 if offset == 0 else 2) if status == 101 else status
            if line["order_status"] in (3, 5):
                line["update_time"] = updated
        yield {
            "order_id": order_id,
            "order_status": status,
            "update_time": updated,
            "sku_order_list": lines,
        }


def _package(order_id, lines, number, *, company, company_name, ship_time):
    tracking_no = f"MOCK{order_id}{number:02d}"
    return {
        "delivery_id": f"{company}_{tracking_no}",
        "company": company,
        "company_name": company_name,
        "tracking_no": tracking_no,
        "ship_time": ship_time,
        "product_info": [
            {
                "sku_order_id": line["order_id"],
                "product_id": line["product_id"],
                "sku_id": line["sku_id"],
                "product_name": CATALOG[line["product_id"] - PRODUCT_BASE][0],
                "product_count": line["item_num"],
            }
            for line in lines
        ],
    }


def _order_detail(order_id, now):
    order = None
    if len(order_id) == 19 and order_id.startswith("91") and order_id.isascii() and order_id.isdigit():
        try:
            day = datetime.strptime(order_id[2:10], "%Y%m%d").date()
        except ValueError:
            day = None
        if day and now.date() - timedelta(days=89) <= day <= now.date():
            order = next((row for row in _shop_orders(day) if row["order_id"] == order_id and row["update_time"] <= int(now.timestamp())), None)
    if order is None:
        return {"code": 40004, "msg": "非法的参数", "sub_code": "isv.parameter-invalid:20014", "sub_msg": "查询订单不存在", "data": None}

    status, lines, updated = order["order_status"], order["sku_order_list"], order["update_time"]
    packages = []
    if status in (3, 5, 101):
        contents = lines[:1] if status in (3, 101) else lines
        ship_time = updated - 300 if status in (3, 5) else updated
        packages.append(_package(order_id, contents, 1, company="shunfeng", company_name="顺丰速运", ship_time=ship_time))
    if status == 3:
        packages.append(_package(order_id, lines[1:], 2, company="zhongtong", company_name="中通快递", ship_time=updated))
    return _success({"shop_order_detail": {**order, "logistics_info": packages}})


def mock_request(method, params, *, clock=shanghai_now):
    if method == "product.listV2":
        rows = [{"product_id": PRODUCT_BASE + index, "name": name, "status": 0} for index, (name, _) in enumerate(CATALOG)]
        return _page(rows, params, first_page=1, list_key="data")
    if method == "sku.list":
        index = params["product_id"] - PRODUCT_BASE
        rows = [{"id": _sku_id(index, variant), "product_id": params["product_id"], "sell_properties": [{"value_name": value} for _, value in attributes]} for variant, attributes in enumerate(_variants(index))]
        return _success({"data": rows})
    if method == "order.searchList":
        start = params["update_time_start"]
        end = params["update_time_end"]
        first_day = datetime.fromtimestamp(start, SHANGHAI).date()
        last_day = datetime.fromtimestamp(end, SHANGHAI).date()
        statuses = {int(filter_item["order_status"]) for filter_item in params.get("combine_status", ())}
        rows = []
        for offset in range((last_day - first_day).days + 1):
            day = first_day + timedelta(days=offset)
            rows.extend(row for row in _shop_orders(day) if start <= row["update_time"] <= end and (not statuses or row["order_status"] in statuses))
        rows.sort(key=lambda row: (row["update_time"], row["order_id"]), reverse=not params["order_asc"])
        return _page(rows, params, first_page=0, list_key="shop_order_list")
    if method == "order.orderDetail":
        return _order_detail(params["shop_order_id"], clock())
    raise ValueError(f"Unknown Doudian mock method: {method}")


class MockOrderSource(DoudianSource):
    def __init__(self, clock=shanghai_now):
        super().__init__(partial(mock_request, clock=clock), "mock-store", "鳕鱼片模拟店铺", "mock", page_size=4)

    def product_id(self, value):
        return "mock-cod-fillet" if value == PRODUCT_BASE else super().product_id(value)

    def sku_id(self, value):
        return COD_SKUS.get(value) or super().sku_id(value)

    def order_line_id(self, row):
        if row.product_id == PRODUCT_BASE:
            # Keep the original local row IDs so existing SQLite data can be resynced.
            day = datetime.fromtimestamp(row.update_time, SHANGHAI).date()
            return f"{day}-{COD_ORDER_KEYS[row.order_id[-3:]]}"
        return super().order_line_id(row)
