import json
import sqlite3
from contextlib import closing, contextmanager
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

from .schema import SalesError

_SCHEMA = """
CREATE TABLE binding (
    owner TEXT PRIMARY KEY, id TEXT UNIQUE NOT NULL, shop_id TEXT NOT NULL,
    shop_name TEXT NOT NULL, checked_at TEXT NOT NULL
);
CREATE TABLE product (
    binding_id TEXT NOT NULL, id TEXT NOT NULL, title TEXT NOT NULL, status TEXT NOT NULL,
    PRIMARY KEY (binding_id,id)
);
CREATE TABLE sku (
    binding_id TEXT NOT NULL, product_id TEXT NOT NULL, id TEXT NOT NULL, label TEXT NOT NULL,
    PRIMARY KEY (binding_id,product_id,id)
);
CREATE TABLE order_line (
    binding_id TEXT NOT NULL, id TEXT NOT NULL, product_id TEXT NOT NULL, sku_id TEXT NOT NULL,
    sku_label TEXT NOT NULL, quantity INTEGER NOT NULL, paid_at TEXT, updated_at TEXT NOT NULL,
    order_type TEXT NOT NULL,
    PRIMARY KEY (binding_id,id)
);
CREATE INDEX order_for_analysis ON order_line (binding_id,product_id,paid_at);
CREATE TABLE coverage (
    binding_id TEXT NOT NULL, day TEXT NOT NULL, synced_through TEXT NOT NULL,
    PRIMARY KEY (binding_id,day)
);
CREATE TABLE result (
    id TEXT PRIMARY KEY, owner TEXT NOT NULL, binding_id TEXT NOT NULL,
    created_at TEXT NOT NULL, payload TEXT NOT NULL
);
CREATE TABLE result_row (
    result_id TEXT NOT NULL REFERENCES result(id) ON DELETE CASCADE,
    position INTEGER NOT NULL, payload TEXT NOT NULL,
    PRIMARY KEY (result_id,position)
);
CREATE TABLE result_cursor (
    id TEXT PRIMARY KEY, result_id TEXT NOT NULL REFERENCES result(id) ON DELETE CASCADE,
    position INTEGER NOT NULL, UNIQUE (result_id,position)
);
CREATE INDEX result_expiry ON result (created_at);
"""


class Repository:
    def __init__(self, path, source):
        self.path = Path(path)
        if not self.path.is_absolute():
            raise ValueError("storage_path must be an absolute deployment-owned path")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.transaction(write=True) as db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version == 0:
                for statement in _SCHEMA.split(";"):
                    if statement.strip():
                        db.execute(statement)
                db.execute("PRAGMA user_version = 1")
            elif version != 1:
                raise ValueError("Unsupported Doudian database version")
            db.execute(
                """CREATE TABLE IF NOT EXISTS order_line_spec (
                    binding_id TEXT NOT NULL, line_id TEXT NOT NULL,
                    updated_at TEXT NOT NULL, specs TEXT NOT NULL,
                    PRIMARY KEY (binding_id,line_id),
                    FOREIGN KEY (binding_id,line_id) REFERENCES order_line(binding_id,id)
                )"""
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS data_source (source TEXT PRIMARY KEY)"
            )
            db.execute(
                """CREATE TABLE IF NOT EXISTS weekly_report_snapshot (
                    id TEXT PRIMARY KEY, owner TEXT NOT NULL, binding_id TEXT NOT NULL,
                    created_at TEXT NOT NULL, payload TEXT NOT NULL
                )"""
            )
            db.execute("CREATE INDEX IF NOT EXISTS weekly_report_snapshot_expiry ON weekly_report_snapshot (created_at)")
            db.execute(
                "INSERT INTO data_source SELECT ? WHERE NOT EXISTS (SELECT 1 FROM data_source)",
                (source,),
            )
            if db.execute("SELECT source FROM data_source").fetchone()[0] != source:
                raise ValueError("Mock and real data require separate storage paths")

    @contextmanager
    def transaction(self, *, write=False):
        with closing(
            sqlite3.connect(self.path, timeout=10, isolation_level=None)
        ) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys = ON")
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            with db:
                yield db

    @staticmethod
    def binding(db, owner):
        return db.execute("SELECT * FROM binding WHERE owner=?", (owner,)).fetchone()

    def save_sync(self, owner, source, products, lines, day, cutoff):
        with self.transaction(write=True) as db:
            binding = self.binding(db, owner)
            if binding is not None and binding["shop_id"] != source.shop_id:
                raise SalesError("BINDING_CHANGED", "店铺绑定已变更，请重新连接")
            binding_id = binding["id"] if binding else uuid4().hex
            db.execute(
                """INSERT INTO binding VALUES (?,?,?,?,?) ON CONFLICT(owner) DO UPDATE SET
                   shop_name=excluded.shop_name, checked_at=excluded.checked_at
                   WHERE excluded.checked_at >= binding.checked_at""",
                (owner, binding_id, source.shop_id, source.shop_name, cutoff),
            )
            if binding and cutoff < binding["checked_at"]:
                return
            for product in products:
                db.execute(
                    """INSERT INTO product VALUES (?,?,?,?) ON CONFLICT(binding_id,id) DO UPDATE SET
                       title=excluded.title, status=excluded.status""",
                    (binding_id, product.product_id, product.title, product.status),
                )
                db.execute(
                    "DELETE FROM sku WHERE binding_id=? AND product_id=?",
                    (binding_id, product.product_id),
                )
                db.executemany(
                    "INSERT INTO sku VALUES (?,?,?,?)",
                    [
                        (binding_id, product.product_id, sku_id, label)
                        for sku_id, label in product.skus
                    ],
                )
            for line in lines:
                paid = line.paid_at.isoformat() if line.paid_at else None
                values = (
                    binding_id,
                    line.order_line_id,
                    line.product_id,
                    line.sku_id,
                    line.sku_label,
                    line.quantity,
                    paid,
                    line.updated_at.isoformat(),
                    line.order_type,
                )
                old = db.execute(
                    "SELECT * FROM order_line WHERE binding_id=? AND id=?",
                    values[:2],
                ).fetchone()
                if old and old["updated_at"] == values[-2] and tuple(old) != values:
                    raise SalesError("DATA_INCOMPLETE", "相同订单版本的统计字段冲突")
                db.execute(
                    """INSERT INTO order_line VALUES (?,?,?,?,?,?,?,?,?)
                       ON CONFLICT(binding_id,id) DO UPDATE SET product_id=excluded.product_id,
                       sku_id=excluded.sku_id, sku_label=excluded.sku_label, quantity=excluded.quantity,
                       paid_at=excluded.paid_at, updated_at=excluded.updated_at, order_type=excluded.order_type
                       WHERE excluded.updated_at > order_line.updated_at""",
                    values,
                )
                if old is None or values[-2] >= old["updated_at"]:
                    self.save_line_specs(db, binding_id, line, values[-2])
            db.execute(
                """INSERT INTO coverage VALUES (?,?,?) ON CONFLICT(binding_id,day) DO UPDATE SET
                   synced_through=excluded.synced_through WHERE excluded.synced_through > coverage.synced_through""",
                (binding_id, day.isoformat(), cutoff),
            )

    @staticmethod
    def save_line_specs(db, binding_id, line, version):
        key = (binding_id, line.order_line_id)
        specs = json.dumps(line.specs, ensure_ascii=False)
        db.execute(
            """INSERT INTO order_line_spec VALUES (?,?,?,?) ON CONFLICT(binding_id,line_id)
               DO UPDATE SET updated_at=excluded.updated_at,specs=excluded.specs
               WHERE excluded.updated_at > order_line_spec.updated_at""",
            (*key, version, specs),
        )
        saved = db.execute(
            "SELECT specs FROM order_line_spec WHERE binding_id=? AND line_id=? AND updated_at=?",
            (*key, version),
        ).fetchone()
        if saved is None or saved["specs"] != specs:
            raise SalesError("DATA_INCOMPLETE", "相同订单版本的规格属性冲突")

    @staticmethod
    def save_result(db, owner, binding_id, now, summary, rows):
        db.execute(
            "DELETE FROM result WHERE created_at <= ?",
            ((now - timedelta(hours=48)).isoformat(),),
        )
        db.execute(
            "INSERT INTO result VALUES (?,?,?,?,?)",
            (
                summary.result_id,
                owner,
                binding_id,
                now.isoformat(),
                summary.model_dump_json(exclude_none=False),
            ),
        )
        db.executemany(
            "INSERT INTO result_row VALUES (?,?,?)",
            [
                (summary.result_id, index, row.model_dump_json())
                for index, row in enumerate(rows)
            ],
        )
        db.executemany(
            "INSERT INTO result_cursor VALUES (?,?,?)",
            [
                (uuid4().hex, summary.result_id, index)
                for index in range(100, len(rows), 100)
            ],
        )

    def result_page(self, owner, binding_id, request, now):
        with self.transaction() as db:
            row = db.execute(
                "SELECT * FROM result WHERE id=? AND owner=? AND binding_id=?",
                (request.result_id, owner, binding_id),
            ).fetchone()
            if row is None:
                raise SalesError("NOT_FOUND", "分析结果不存在")
            if row["created_at"] <= (now - timedelta(hours=24)).isoformat():
                raise SalesError(
                    "RESULT_EXPIRED",
                    "分析结果已过期，请重新查询",
                    next_action="rerun_query",
                )
            offset = 0
            if request.cursor:
                cursor = db.execute(
                    "SELECT position FROM result_cursor WHERE id=? AND result_id=?",
                    (request.cursor, request.result_id),
                ).fetchone()
                if cursor is None:
                    raise SalesError("NOT_FOUND", "分页记录不存在")
                offset = cursor["position"]
            rows = db.execute(
                "SELECT payload FROM result_row WHERE result_id=? AND position>=? ORDER BY position LIMIT 100",
                (request.result_id, offset),
            )
            next_cursor = db.execute(
                "SELECT id FROM result_cursor WHERE result_id=? AND position=?",
                (request.result_id, offset + 100),
            ).fetchone()
            return {
                **json.loads(row["payload"]),
                "rows": [json.loads(item["payload"]) for item in rows],
                "next_cursor": next_cursor["id"] if next_cursor else None,
            }

    def save_weekly_snapshot(self, report_id, owner, binding_id, report, now):
        with self.transaction(write=True) as db:
            db.execute("DELETE FROM weekly_report_snapshot WHERE created_at <= ?", ((now - timedelta(hours=48)).isoformat(),))
            db.execute(
                "INSERT INTO weekly_report_snapshot VALUES (?,?,?,?,?)",
                (report_id, owner, binding_id, now.isoformat(), json.dumps(report, ensure_ascii=False)),
            )

    def weekly_snapshot(self, owner, report_id, now):
        with self.transaction() as db:
            row = db.execute(
                """SELECT s.created_at,s.payload FROM weekly_report_snapshot s
                   JOIN binding b ON b.id=s.binding_id AND b.owner=s.owner
                   WHERE s.id=? AND s.owner=?""",
                (report_id, owner),
            ).fetchone()
        if row is None or row["created_at"] <= (now - timedelta(hours=24)).isoformat():
            raise SalesError("NOT_FOUND", "周报已过期或不可访问，请在抖店助手中重新生成")
        return json.loads(row["payload"])
