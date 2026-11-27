from calendar import monthrange
from collections import Counter
from datetime import timedelta
from itertools import groupby
from uuid import uuid4

from .schema import (
    AnalysisReady,
    Bucket,
    Comparison,
    Coverage,
    DateRange,
    Facts,
    GroupRow,
    Metrics,
    SalesError,
)

_ONE_DAY = timedelta(days=1)


def days(start, end):
    return (start + timedelta(days=offset) for offset in range((end - start).days + 1))


def month_end(day):
    return day.replace(day=monthrange(day.year, day.month)[1])


def periods(request):
    start, end = request.start_date, request.end_date
    if request.granularity == "total":
        yield Bucket(start_date=start, end_date=end)
    elif request.granularity == "day":
        for day in days(start, end):
            yield Bucket(start_date=day, end_date=day)
    else:
        while start <= end:
            last = month_end(start)
            yield Bucket(
                start_date=start,
                end_date=min(end, last),
                partial=start.day != 1 or end < last,
            )
            start = last + _ONE_DAY


def comparison_dates(request):
    if request.comparison == "none":
        return None
    end = request.start_date - _ONE_DAY
    if request.comparison == "previous_calendar_month":
        if request.start_date.day != 1 or request.end_date != month_end(request.start_date):
            raise SalesError("INVALID_DATE_RANGE", "上个自然月对比要求选择完整的单个自然月")
        return end.replace(day=1), end
    return end - (request.end_date - request.start_date), end


def coverage(db, binding_id, start, end):
    records = {
        row["day"]: row["synced_through"]
        for row in db.execute(
            "SELECT day,synced_through FROM coverage WHERE binding_id=? AND day BETWEEN ? AND ?",
            (binding_id, start.isoformat(), end.isoformat()),
        )
    }
    covered = []
    missing = []
    for available, dates in groupby(days(start, end), key=lambda day: day.isoformat() in records):
        interval = list(dates)
        segment = {"start_date": interval[0], "end_date": interval[-1]}
        if available:
            covered.append(segment)
        else:
            missing.append({**segment, "reason": "支付日覆盖尚未确认"})
    return Coverage(
        status="incomplete" if missing else "complete",
        covered_ranges=covered,
        missing_ranges=missing,
        synced_through=min(records.values(), default=None),
    )


def paid_date_bounds(start, end):
    return start.isoformat(), (end + _ONE_DAY).isoformat()


def read_lines(db, binding_id, product_ids, start, end):
    placeholders = ",".join("?" for _ in product_ids)
    return db.execute(
        f"""SELECT product_id,sku_id,sku_label,quantity,substr(paid_at,1,10) AS day
            FROM order_line WHERE binding_id=? AND product_id IN ({placeholders})
            AND paid_at >= ? AND paid_at < ?
            ORDER BY paid_at,updated_at,id""",
        (binding_id, *product_ids, *paid_date_bounds(start, end)),
    )


def analyze(repository, owner, request, source, now, *, expected_binding_id=None):
    start, end = request.start_date, request.end_date
    if start > end or (end - start).days >= 366 or end > now.date() or start.year < 1900:
        raise SalesError("INVALID_DATE_RANGE", "请选择 366 天内的有效日期范围")
    if end == now.date():
        raise SalesError("DATE_NOT_COMPLETE", "请选择北京时间昨天或更早的日期")
    if set(request.metrics) != {"paid_units"}:
        raise SalesError("UNSUPPORTED_METRIC", "当前支持支付件数")
    compare = comparison_dates(request)
    with repository.transaction(write=True) as db:
        binding = repository.binding(db, owner)
        if binding is None:
            raise SalesError("NOT_CONNECTED", "请先连接店铺")
        binding_id = binding["id"]
        if expected_binding_id is not None and binding_id != expected_binding_id:
            raise SalesError("BINDING_CHANGED", "店铺绑定已变更")
        products = {}
        labels = {}
        for product_id in request.product_ids:
            product = db.execute(
                "SELECT title FROM product WHERE binding_id=? AND id=?",
                (binding_id, product_id),
            ).fetchone()
            if product is None:
                raise SalesError("UNKNOWN_PRODUCT", "所选商品不属于当前店铺")
            products[product_id] = product["title"]
            for sku in db.execute(
                "SELECT id,label FROM sku WHERE binding_id=? AND product_id=?",
                (binding_id, product_id),
            ):
                labels[product_id, sku["id"]] = sku["label"]

        current = coverage(db, binding_id, start, end)
        if current.missing_ranges:
            raise SalesError("DATA_INCOMPLETE", "查询区间内有尚未确认覆盖的支付日", coverage=current)
        by_day, by_sku, daily_skus = Counter(), Counter(), Counter()
        historical_labels = {}
        for line in read_lines(db, binding_id, products, start, end):
            key = (line["product_id"], line["sku_id"])
            historical_labels[key] = line["sku_label"]
            by_day[line["day"]] += line["quantity"]
            by_sku[key] += line["quantity"]
            daily_skus[line["day"], *key] += line["quantity"]
        labels = {**historical_labels, **labels}
        total = sum(by_day.values())
        ranking = sorted(labels, key=lambda key: (-by_sku[key], key))
        sku_totals = [
            {
                "product_id": product_id,
                "sku_id": sku_id,
                "label": labels[product_id, sku_id],
                "paid_units": by_sku[product_id, sku_id],
                "share_pct": round(by_sku[product_id, sku_id] * 100 / total, 2) if total else 0,
            }
            for product_id, sku_id in ranking[:20]
        ]
        facts = Facts(top_sku=None, peak_day=None, sku_totals=sku_totals)
        if total:
            peak = min(by_day, key=lambda day: (-by_day[day], day))
            facts = Facts(
                top_sku=sku_totals[0],
                peak_day={"date": peak, "paid_units": by_day[peak]},
                sku_totals=sku_totals,
            )
        comparison = None
        if compare:
            previous = coverage(db, binding_id, *compare)
            paid = delta = percentage = None
            if previous.status == "complete":
                paid = sum(line["quantity"] for line in read_lines(db, binding_id, products, *compare))
                delta = total - paid
                percentage = round(delta * 100 / paid, 2) if paid else None
            comparison = Comparison(
                start_date=compare[0],
                end_date=compare[1],
                status=previous.status,
                coverage=previous,
                paid_units=paid,
                delta_units=delta,
                delta_pct=percentage,
            )

        rows = []
        keys = sorted(labels) if request.breakdown == "sku" else [(key, None) for key in sorted(products)]
        for bucket in periods(request):
            bucket_totals = Counter()
            bucket_days = [day.isoformat() for day in days(bucket.start_date, bucket.end_date)]
            for product_id, sku_id in labels:
                units = sum(daily_skus[day, product_id, sku_id] for day in bucket_days)
                bucket_totals[product_id, sku_id if request.breakdown == "sku" else None] += units
            for product_id, sku_id in keys:
                rows.append(
                    GroupRow(
                        bucket=bucket,
                        product_id=product_id,
                        product_label=products[product_id],
                        sku_id=sku_id,
                        sku_label=labels.get((product_id, sku_id)),
                        metrics=Metrics(paid_units=bucket_totals[product_id, sku_id]),
                    )
                )
        result = AnalysisReady(
            result_id=uuid4().hex,
            source=source,
            period=DateRange(start_date=start, end_date=end),
            coverage=current,
            totals=Metrics(paid_units=total),
            facts=facts,
            comparison=comparison,
            truncated=bool(rows),
        )
        repository.save_result(db, owner, binding_id, now, result, rows)
        return result.model_dump(mode="json")
