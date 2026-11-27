"""Normalize Doudian catalog, order and shipping responses."""

from dataclasses import dataclass
from datetime import datetime, time

from pydantic import BaseModel, Field, PositiveInt, ValidationError

from .schema import SHANGHAI, SalesError

ORDER_STATUS_LABELS = {
    1: "待确认/待支付",
    2: "待发货",
    3: "已发货",
    4: "已取消",
    5: "已完成",
    21: "发货前退款完结",
    22: "发货后退款完结",
    39: "收货后退款完结",
    101: "部分发货",
    103: "部分支付",
    105: "已支付",
}


def shanghai_timestamp(value):
    try:
        return datetime.fromtimestamp(value, SHANGHAI).isoformat()
    except (OverflowError, OSError, ValueError):
        raise SalesError("DATA_INCOMPLETE", "抖店订单时间无法核对") from None


@dataclass(frozen=True)
class Product:
    product_id: str
    title: str
    status: str
    skus: tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class OrderLine:
    order_line_id: str
    product_id: str
    sku_id: str
    sku_label: str
    quantity: int
    paid_at: datetime | None
    updated_at: datetime
    order_type: str
    specs: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class OrderPage:
    lines: tuple[OrderLine, ...]
    total: int
    has_more: bool
    order_ids: tuple[str, ...]


class ProductRow(BaseModel):
    product_id: PositiveInt
    name: str = Field(min_length=1)
    status: int


class SellProperty(BaseModel):
    value_name: str = Field(min_length=1)


class SkuRow(BaseModel):
    id: PositiveInt
    product_id: PositiveInt
    sell_properties: list[SellProperty] = Field(default_factory=list)
    spec_detail_name1: str = ""
    spec_detail_name2: str = ""
    spec_detail_name3: str = ""

    def label(self):
        values = [prop.value_name for prop in self.sell_properties]
        legacy_values = filter(None, (self.spec_detail_name1, self.spec_detail_name2, self.spec_detail_name3))
        return " / ".join(values or legacy_values) or str(self.id)


class OrderSpec(BaseModel):
    name: str
    value: str = Field(min_length=1)


class OrderSkuRow(BaseModel):
    order_id: str = Field(min_length=1)
    product_id: PositiveInt
    sku_id: PositiveInt
    item_num: PositiveInt
    pay_time: int = Field(ge=0)
    update_time: PositiveInt
    order_type: int
    trade_type: int
    spec: list[OrderSpec]


class ShopOrderRow(BaseModel):
    order_id: str = Field(min_length=1)
    sku_order_list: list[OrderSkuRow] = Field(min_length=1)


class PageFields(BaseModel):
    page: int = Field(ge=0)
    size: int = Field(gt=0, le=100)
    total: int = Field(ge=0)

    def read_page(self, requested, rows, first_page):
        offset = (self.page - first_page) * self.size
        expected = max(0, min(self.size, self.total - offset))
        if self.page != requested or len(rows) != expected:
            raise SalesError("DATA_INCOMPLETE", "抖店分页数量或页码不一致")
        return offset + len(rows) < self.total


class ProductList(PageFields):
    data: list[ProductRow]


class SkuList(BaseModel):
    data: list[SkuRow]


class ShopOrderList(PageFields):
    shop_order_list: list[ShopOrderRow]


class ShippingOrderRow(BaseModel):
    order_id: str = Field(min_length=1)
    order_status: int
    update_time: PositiveInt

    def summary(self):
        return {
            "order_id": self.order_id,
            "order_status": self.order_status,
            "order_status_label": ORDER_STATUS_LABELS.get(self.order_status, "未知状态"),
            "updated_at": shanghai_timestamp(self.update_time),
        }


class ShippingOrderList(PageFields):
    shop_order_list: list[ShippingOrderRow]


class PackageItemRow(BaseModel):
    sku_order_id: str = Field(min_length=1)
    product_id: PositiveInt
    sku_id: PositiveInt
    product_name: str
    product_count: PositiveInt


class PackageRow(BaseModel):
    delivery_id: str = Field(min_length=1)
    company: str
    company_name: str
    tracking_no: str
    ship_time: int = Field(ge=0)
    product_info: list[PackageItemRow] | None = None


class ShippingOrderDetail(ShippingOrderRow):
    logistics_info: list[PackageRow] | None = None


class ShippingDetailResponse(BaseModel):
    shop_order_detail: ShippingOrderDetail


class DoudianSource:
    def __init__(self, request, shop_id, shop_name, source, *, page_size=100):
        self.request = request
        self.shop_id = shop_id
        self.shop_name = shop_name
        self.source = source
        self.page_size = page_size

    def product_id(self, value):
        return str(value)

    def sku_id(self, value):
        return str(value)

    def order_line_id(self, row):
        return row.order_id

    def read(self, method, params, schema):
        response = self.request(method, params)
        if not isinstance(response, dict):
            raise SalesError("DATA_INCOMPLETE", f"抖店 {method} 响应字段无法核验")
        if (code := response.get("code")) != 10000:
            not_found_codes = ("isv.parameter-invalid:20014", "isv.parameter-invalid:20001")
            if method == "order.orderDetail" and code == 40004 and response.get("sub_code") in not_found_codes:
                raise SalesError("ORDER_NOT_FOUND", "未找到该父订单，请核对抖店父订单号")
            raise SalesError("DATA_INCOMPLETE", f"抖店 {method} 返回错误，数据未标记为完整")
        try:
            return schema.model_validate(response.get("data"), strict=True)
        except ValidationError:
            raise SalesError("DATA_INCOMPLETE", f"抖店 {method} 响应字段无法核验") from None

    def order_shipping(self, order_id):
        row = self.read("order.orderDetail", {"shop_order_id": order_id}, ShippingDetailResponse).shop_order_detail
        if row.order_id != order_id:
            raise SalesError("DATA_INCOMPLETE", "抖店返回的订单号与查询不一致")
        packages = [
            {
                "delivery_id": package.delivery_id,
                "company": package.company,
                "company_name": package.company_name,
                "tracking_no": package.tracking_no,
                "shipped_at": shanghai_timestamp(package.ship_time) if package.ship_time else None,
                "items": [
                    {
                        "sku_order_id": item.sku_order_id,
                        "product_id": self.product_id(item.product_id),
                        "sku_id": self.sku_id(item.sku_id),
                        "product_name": item.product_name,
                        "quantity": item.product_count,
                    }
                    for item in package.product_info or ()
                ],
            }
            for package in row.logistics_info or ()
        ]
        return {**row.summary(), "packages": packages}

    def shipping_orders(self, start, end, *, order_status, page, page_size):
        params = {
            "update_time_start": int(start.timestamp()),
            "update_time_end": int(end.timestamp()),
            "order_by": "update_time",
            "order_asc": False,
            "page": page,
            "size": page_size,
        }
        if order_status is not None:
            params["combine_status"] = [{"order_status": str(order_status)}]
        result = self.read("order.searchList", params, ShippingOrderList)
        rows = result.shop_order_list
        has_more = result.read_page(page, rows, first_page=0)
        if order_status is not None and any(row.order_status != order_status for row in rows):
            raise SalesError("DATA_INCOMPLETE", "抖店返回的订单状态与筛选条件不一致")
        return {
            "items": [row.summary() for row in rows],
            "total": result.total,
            "page": result.page,
            "page_size": result.size,
            "next_page": page + 1 if has_more and page < 99 else None,
            "truncated": has_more and page == 99,
        }

    def products(self):
        products = {}
        total = None
        for page in range(1, 101):
            result = self.read("product.listV2", {"page": page, "size": self.page_size}, ProductList)
            has_more = result.read_page(page, result.data, first_page=1)
            if total is None:
                total = result.total
            if total != result.total:
                raise SalesError("DATA_INCOMPLETE", "抖店商品分页总数发生变化")
            for row in result.data:
                if row.product_id in products:
                    raise SalesError("DATA_INCOMPLETE", "抖店商品分页存在重复记录")
                skus = self.read("sku.list", {"product_id": row.product_id}, SkuList).data
                if any(sku.product_id != row.product_id for sku in skus) or len({sku.id for sku in skus}) != len(skus):
                    raise SalesError("DATA_INCOMPLETE", "抖店规格归属或编号无法核验")
                products[row.product_id] = Product(
                    self.product_id(row.product_id),
                    row.name,
                    {0: "active", 1: "inactive", 2: "deleted"}.get(row.status, str(row.status)),
                    tuple((self.sku_id(sku.id), sku.label()) for sku in skus),
                )
            if not has_more:
                return tuple(products.values())
        raise SalesError("DATA_INCOMPLETE", "抖店商品列表未完成分页")

    def orders(self, day, cutoff, page):
        result = self.read(
            "order.searchList",
            {
                "update_time_start": int(datetime.combine(day, time.min, SHANGHAI).timestamp()),
                "update_time_end": int(cutoff.timestamp()),
                "order_by": "update_time",
                "order_asc": True,
                "page": page,
                "size": self.page_size,
            },
            ShopOrderList,
        )
        has_more = result.read_page(page, result.shop_order_list, first_page=0)
        try:
            lines = tuple(
                OrderLine(
                    self.order_line_id(row),
                    self.product_id(row.product_id),
                    self.sku_id(row.sku_id),
                    " / ".join(part.value for part in row.spec) or self.sku_id(row.sku_id),
                    row.item_num,
                    datetime.fromtimestamp(row.pay_time, SHANGHAI) if row.pay_time else None,
                    datetime.fromtimestamp(row.update_time, SHANGHAI),
                    "ordinary" if row.order_type == row.trade_type == 0 else "unsupported",
                    tuple(sorted((part.name.strip(), part.value.strip()) for part in row.spec)),
                )
                for order in result.shop_order_list
                for row in order.sku_order_list
            )
        except (OverflowError, OSError, ValueError):
            raise SalesError("DATA_INCOMPLETE", "抖店订单时间无法核验") from None
        order_ids = tuple(order.order_id for order in result.shop_order_list)
        return OrderPage(lines, result.total, has_more, order_ids)
