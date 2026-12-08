"""Small single-process SQLite repository with atomic account/order commits."""

import hashlib
import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path

from trader.domain import Order, Portfolio, utcnow


def encode(value):
    if hasattr(value, "model_dump"):
        value = value.model_dump(mode="json")
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)


class Store:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.path, isolation_level=None, check_same_thread=False, timeout=10)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            PRAGMA journal_mode=WAL; PRAGMA synchronous=FULL; PRAGMA foreign_keys=ON;
            CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS orders (id TEXT PRIMARY KEY, decision_id TEXT UNIQUE NOT NULL, value TEXT NOT NULL);
            CREATE INDEX IF NOT EXISTS orders_active_state ON orders(json_extract(value, '$.state'))
            WHERE json_extract(value, '$.state') IN ('SUBMITTING', 'UNKNOWN', 'OPEN', 'PARTIAL');
            CREATE TABLE IF NOT EXISTS records (seq INTEGER PRIMARY KEY, kind TEXT NOT NULL, ts TEXT NOT NULL, value TEXT NOT NULL);
            CREATE INDEX IF NOT EXISTS records_kind ON records(kind,seq DESC);
            CREATE INDEX IF NOT EXISTS records_equity_ts ON records(ts) WHERE kind='equity';
            CREATE TABLE IF NOT EXISTS audit (seq INTEGER PRIMARY KEY, ts TEXT NOT NULL, kind TEXT NOT NULL,
              payload TEXT NOT NULL, prev TEXT NOT NULL, digest TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS usage (id TEXT PRIMARY KEY, ts TEXT NOT NULL, tokens INTEGER NOT NULL,
              cost REAL NOT NULL, status TEXT NOT NULL);
        """)

    @contextmanager
    def transaction(self):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self.db.execute("ROLLBACK")
            raise
        else:
            self.db.execute("COMMIT")

    def get(self, key, default=None):
        row = self.db.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
        return json.loads(row["value"]) if row else default

    def put(self, key, value):
        self.db.execute(
            "INSERT INTO kv VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, encode(value))
        )

    def portfolio(self):
        return Portfolio.model_validate(self.get("portfolio", {}))

    def save_portfolio(self, p):
        self.put("portfolio", p)

    def order(self, order_id):
        row = self.db.execute("SELECT value FROM orders WHERE id=? OR decision_id=?", (order_id, order_id)).fetchone()
        return Order.model_validate_json(row["value"]) if row else None

    def save_order(self, order):
        self.db.execute(
            "INSERT INTO orders VALUES (?,?,?) ON CONFLICT(id) DO UPDATE SET value=excluded.value",
            (order.id, order.decision_id, encode(order)),
        )

    def orders(self, limit=1000):
        return [
            Order.model_validate_json(r["value"])
            for r in self.db.execute("SELECT value FROM orders ORDER BY rowid DESC LIMIT ?", (limit,))
        ]

    def active_orders(self):
        rows = self.db.execute(
            "SELECT value FROM orders WHERE json_extract(value, '$.state') IN ('SUBMITTING', 'UNKNOWN', 'OPEN', 'PARTIAL') ORDER BY rowid"
        )
        return [Order.model_validate_json(row['value']) for row in rows]

    def record(self, kind, data):
        self.db.execute("INSERT INTO records(kind,ts,value) VALUES(?,?,?)", (kind, utcnow().isoformat(), encode(data)))

    def records(self, kind, limit=100):
        return [
            json.loads(r["value"])
            for r in self.db.execute("SELECT value FROM records WHERE kind=? ORDER BY seq DESC LIMIT ?", (kind, limit))
        ]

    def equity_history(self, since):
        """Keep the first, last, lowest and highest marks in each five-minute interval."""
        rows = self.db.execute(
            """
            WITH points AS (
                SELECT seq, ts, json_extract(value, '$.equity') AS equity, unixepoch(ts) / 300 AS bucket
                FROM records WHERE kind = 'equity' AND ts >= ?
            ), ranked AS (
                SELECT seq, ts, equity,
                    row_number() OVER (PARTITION BY bucket ORDER BY ts, seq) AS first_mark,
                    row_number() OVER (PARTITION BY bucket ORDER BY ts DESC, seq DESC) AS last_mark,
                    row_number() OVER (PARTITION BY bucket ORDER BY equity, ts, seq) AS low_mark,
                    row_number() OVER (PARTITION BY bucket ORDER BY equity DESC, ts, seq) AS high_mark
                FROM points
            )
            SELECT ts, equity FROM ranked
            WHERE 1 IN (first_mark, last_mark, low_mark, high_mark)
            ORDER BY ts, seq
            """,
            (since.isoformat(),),
        )
        return [dict(row) for row in rows]

    def audit(self, kind, data):
        ts, payload = utcnow().isoformat(), encode(data)
        row = self.db.execute("SELECT digest FROM audit ORDER BY seq DESC LIMIT 1").fetchone()
        prev = row["digest"] if row else "0" * 64
        digest = hashlib.sha256((prev + ts + kind + payload).encode()).hexdigest()
        self.db.execute(
            "INSERT INTO audit(ts,kind,payload,prev,digest) VALUES(?,?,?,?,?)", (ts, kind, payload, prev, digest)
        )

        return ts

    def verify_audit(self):
        prev = "0" * 64
        for r in self.db.execute("SELECT * FROM audit ORDER BY seq"):
            digest = hashlib.sha256((prev + r["ts"] + r["kind"] + r["payload"]).encode()).hexdigest()
            if r["prev"] != prev or digest != r["digest"]:
                return False
            prev = digest
        return True

    def backup(self, path):
        dest = sqlite3.connect(path)
        try:
            self.db.backup(dest)
        finally:
            dest.close()

    def close(self):
        self.db.close()
