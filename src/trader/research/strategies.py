"""Versioned declarative candidates and human-gated approval evidence; never executes code."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import threading
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path


@dataclass(frozen=True)
class StrategyCandidate:
    id: str
    name: str
    version: int
    parameters: dict
    fingerprint: str
    status: str
    created_at: str
    approved_at: str | None
    evidence: tuple[dict, ...]


def _json(value):
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    if len(encoded) > 100_000:
        raise ValueError("Record exceeds 100 KB")
    return encoded


class StrategyRegistry:
    def __init__(self, path: str | Path):
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(str(path), timeout=10, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA foreign_keys=ON")
        self._db.executescript("""
            CREATE TABLE IF NOT EXISTS candidates (
                id TEXT PRIMARY KEY, name TEXT NOT NULL, version INTEGER NOT NULL,
                parameters TEXT NOT NULL, fingerprint TEXT NOT NULL, status TEXT NOT NULL,
                created_at TEXT NOT NULL, approved_at TEXT, UNIQUE(name,version)
            );
            CREATE TABLE IF NOT EXISTS evidence (
                seq INTEGER PRIMARY KEY AUTOINCREMENT, candidate_id TEXT NOT NULL REFERENCES candidates(id),
                stage TEXT NOT NULL, passed INTEGER NOT NULL, details TEXT NOT NULL, created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS approvals (
                seq INTEGER PRIMARY KEY AUTOINCREMENT, candidate_id TEXT NOT NULL REFERENCES candidates(id),
                created_at TEXT NOT NULL, evidence_seq INTEGER NOT NULL
            );
        """)

    def register(self, name: str, parameters: dict) -> StrategyCandidate:
        if not re.fullmatch(r"[A-Za-z0-9가-힣_.-]{1,80}", name) or not isinstance(parameters, dict):
            raise ValueError("Strategy name or parameters are invalid")
        payload = _json(parameters)
        fingerprint = hashlib.sha256(payload.encode()).hexdigest()
        identifier, timestamp = str(uuid.uuid4()), datetime.now(timezone.utc).isoformat()
        with self._lock, self._db:
            self._db.execute("BEGIN IMMEDIATE")
            version = self._db.execute(
                "SELECT COALESCE(MAX(version),0)+1 FROM candidates WHERE name=?", (name,)
            ).fetchone()[0]
            self._db.execute(
                "INSERT INTO candidates VALUES (?,?,?,?,?,?,?,?)",
                (identifier, name, version, payload, fingerprint, "candidate", timestamp, None),
            )
        return self.get(identifier)

    def get(self, identifier: str) -> StrategyCandidate:
        with self._lock:
            row = self._db.execute("SELECT * FROM candidates WHERE id=?", (identifier,)).fetchone()
            if row is None:
                raise KeyError(identifier)
            evidence = tuple(
                dict(
                    stage=e["stage"],
                    passed=bool(e["passed"]),
                    details=json.loads(e["details"]),
                    created_at=e["created_at"],
                    seq=e["seq"],
                )
                for e in self._db.execute("SELECT * FROM evidence WHERE candidate_id=? ORDER BY seq", (identifier,))
            )
            return StrategyCandidate(
                row["id"],
                row["name"],
                row["version"],
                json.loads(row["parameters"]),
                row["fingerprint"],
                row["status"],
                row["created_at"],
                row["approved_at"],
                evidence,
            )

    def list(self) -> list[StrategyCandidate]:
        with self._lock:
            ids = [row[0] for row in self._db.execute("SELECT id FROM candidates ORDER BY name,version")]
            return [self.get(identifier) for identifier in ids]

    def record_evidence(self, identifier: str, stage: str, *, passed: bool, details: dict) -> StrategyCandidate:
        if stage not in ("backtest", "paper") or type(passed) is not bool or not isinstance(details, dict):
            raise ValueError("Evidence requires a backtest/paper stage, boolean result and details")
        payload = _json(details)
        with self._lock, self._db:
            self._db.execute("BEGIN IMMEDIATE")
            self.get(identifier)
            self._db.execute(
                "INSERT INTO evidence(candidate_id,stage,passed,details,created_at) VALUES (?,?,?,?,?)",
                (identifier, stage, int(passed), payload, datetime.now(timezone.utc).isoformat()),
            )
            # Any changed evidence invalidates approval; reapproval binds to current evidence.
            self._db.execute("UPDATE candidates SET status='candidate', approved_at=NULL WHERE id=?", (identifier,))
        return self.get(identifier)

    def promote_live(self, identifier: str, *, user_approved: bool = False) -> StrategyCandidate:
        """Approval record only. Caller must authenticate the user; this never enables a broker."""
        if user_approved is not True:
            raise PermissionError("Explicit user approval is required")
        with self._lock, self._db:
            self._db.execute("BEGIN IMMEDIATE")
            candidate = self.get(identifier)
            latest = {entry["stage"]: entry for entry in candidate.evidence}
            if any(stage not in latest or not latest[stage]["passed"] for stage in ("backtest", "paper")):
                raise ValueError("Passing backtest and paper evidence are required for this version")
            timestamp = datetime.now(timezone.utc).isoformat()
            self._db.execute(
                "UPDATE candidates SET status='live_approved', approved_at=? WHERE id=?", (timestamp, identifier)
            )
            self._db.execute(
                "INSERT INTO approvals(candidate_id,created_at,evidence_seq) VALUES (?,?,?)",
                (identifier, timestamp, max(entry["seq"] for entry in latest.values())),
            )
        return self.get(identifier)

    def close(self):
        with self._lock:
            self._db.close()
