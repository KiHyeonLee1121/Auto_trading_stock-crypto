"""Local record of the information actually available to the Upbit paper engine."""

import json
import sqlite3
import zlib
from contextlib import closing
from dataclasses import asdict
from datetime import datetime, timezone

from trader.domain import Tick
from trader.local_strategy import MinuteBar
from trader.store import encode


class MarketTape:
    filename = "upbit-tape.db"

    def __init__(self, data_dir):
        self.path = data_dir / self.filename
        self.db = sqlite3.connect(self.path, isolation_level=None, timeout=5)
        self.db.executescript("""
            PRAGMA journal_mode=WAL;
            PRAGMA synchronous=NORMAL;
            CREATE TABLE IF NOT EXISTS tape (
                seq INTEGER PRIMARY KEY, received_us INTEGER NOT NULL, kind TEXT NOT NULL,
                symbol TEXT NOT NULL, payload BLOB NOT NULL
            );
            CREATE INDEX IF NOT EXISTS tape_time ON tape(received_us, seq);
            CREATE INDEX IF NOT EXISTS tape_bars ON tape(symbol, received_us) WHERE kind='bars';
        """)

    def append(self, received_at, kind, symbol, value):
        self.db.execute(
            "INSERT INTO tape(received_us, kind, symbol, payload) VALUES (?, ?, ?, ?)",
            (round(received_at.timestamp() * 1000000), kind, symbol, zlib.compress(encode(value).encode(), 1)),
        )

    def bars(self, received_at, symbol, bars):
        self.append(received_at, "bars", symbol, [asdict(bar) for bar in bars])

    def close(self):
        self.db.close()

    @staticmethod
    def read(path, start, end):
        cutoff = round(start.timestamp() * 1000000)
        end_us = round(end.timestamp() * 1000000)
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)) as db:
            db.execute("BEGIN")
            # Prime instruments with the latest candles available before the interval.
            previous = db.execute(
                """
                SELECT received_us, kind, symbol, payload FROM tape
                WHERE seq IN (
                    SELECT MAX(seq) FROM tape WHERE kind='bars' AND received_us < ? GROUP BY symbol
                ) ORDER BY received_us, seq
            """,
                (cutoff,),
            )
            for row in previous:
                yield MarketTape.decode(row)
            for row in db.execute(
                """
                SELECT received_us, kind, symbol, payload FROM tape
                WHERE received_us >= ? AND received_us <= ? ORDER BY received_us, seq
            """,
                (cutoff, end_us),
            ):
                yield MarketTape.decode(row)

    @staticmethod
    def decode(row):
        received_us, kind, symbol, payload = row
        received_at = datetime.fromtimestamp(received_us / 1000000, timezone.utc)
        raw = zlib.decompress(payload)
        if kind == "tick":
            return received_at, kind, symbol, Tick.model_validate_json(raw)
        return (
            received_at,
            kind,
            symbol,
            [MinuteBar(**(item | {"start": datetime.fromisoformat(item["start"])})) for item in json.loads(raw)],
        )
