import asyncio
import logging
from dataclasses import replace
from datetime import datetime, time, timedelta

from .schema import SHANGHAI, SalesError

logger = logging.getLogger(__name__)


class SyncService:
    def __init__(self, sales):
        self.sales = sales
        self.stopping = asyncio.Event()
        self.worker = None

    async def start(self, deps):
        self.worker = asyncio.create_task(self.run())

    async def stop(self):
        self.stopping.set()
        if self.worker is not None:
            await self.worker

    async def run(self):
        while not self.stopping.is_set():
            try:
                await asyncio.to_thread(self.sales.refresh_connection)
            except SalesError as error:
                failure = error.payload()
                logger.info(
                    "Doudian synchronization deferred: %s (%s)",
                    failure["code"],
                    failure["trace_id"],
                )
            except Exception as error:
                logger.warning("Doudian synchronization failed: %s", type(error).__name__)
            try:
                await asyncio.wait_for(self.stopping.wait(), timeout=300)
            except TimeoutError:
                continue


def synchronize(repository, source, owner, day, now):
    close = datetime.combine(day + timedelta(days=1), time.min, SHANGHAI)
    if now < close + timedelta(minutes=10):
        raise SalesError("DATA_INCOMPLETE", "支付日尚处于数据可见性缓冲期", retryable=True)
    products = source.products()
    product_ids = {product.product_id for product in products}
    lines = {}
    expected = None
    order_ids = set()
    for page_number in range(100):
        page = source.orders(day, now, page_number)
        if expected is None:
            expected = page.total
        seen = len(order_ids)
        order_ids.update(page.order_ids)
        if page.total != expected or len(order_ids) != seen + len(page.order_ids) or len(order_ids) > expected or page.has_more != (len(order_ids) < expected):
            raise SalesError("DATA_INCOMPLETE", "订单分页校验失败")
        for line in page.lines:
            if (
                not line.order_line_id
                or not line.sku_id
                or line.product_id not in product_ids
                or type(line.quantity) is not int
                or line.quantity <= 0
                or line.order_type != "ordinary"
                or line.updated_at.utcoffset() is None
                or (line.paid_at is not None and line.paid_at.utcoffset() is None)
            ):
                raise SalesError("DATA_INCOMPLETE", "订单字段或支付归属无法确认")
            line = replace(
                line,
                updated_at=line.updated_at.astimezone(SHANGHAI),
                paid_at=line.paid_at.astimezone(SHANGHAI) if line.paid_at else None,
            )
            previous = lines.get(line.order_line_id)
            if previous is not None:
                raise SalesError("DATA_INCOMPLETE", "订单窗口出现重复记录")
            lines[line.order_line_id] = line
        if not page.has_more:
            repository.save_sync(owner, source, products, lines.values(), day, now.isoformat())
            return
    raise SalesError("DATA_INCOMPLETE", "订单窗口未完成翻页")
