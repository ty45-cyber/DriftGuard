from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path
from typing import Any
from driftguard.models import AuditRecord, ReviewStatus


def compute_hash(
    seq: int, run_id: str, timestamp: str, stage: str, actor: str, payload: dict[str, Any], prev_hash: str
) -> str:
    canonical = json.dumps(
        {
            "seq": seq,
            "run_id": run_id,
            "timestamp": timestamp,
            "stage": stage,
            "actor": actor,
            "payload": payload,
            "prev_hash": prev_hash,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class DriftGuardStore:
    def __init__(self, db_path: str = "driftguard.db") -> None:
        self.db_path = db_path
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, isolation_level=None)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS pull_requests (
                    pr_id TEXT PRIMARY KEY,
                    repo_id TEXT NOT NULL,
                    status TEXT NOT NULL,
                    version INTEGER NOT NULL,
                    reasons_json TEXT NOT NULL DEFAULT '[]'
                );
                CREATE TABLE IF NOT EXISTS processed_events (
                    idempotency_key TEXT PRIMARY KEY,
                    run_id TEXT NOT NULL,
                    pr_id TEXT NOT NULL,
                    status TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS github_reviews (
                    review_key TEXT PRIMARY KEY,
                    run_id TEXT NOT NULL,
                    review_id TEXT NOT NULL,
                    html_url TEXT NOT NULL,
                    status TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS kill_switch (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    active INTEGER NOT NULL,
                    reason TEXT NOT NULL DEFAULT ''
                );
                INSERT OR IGNORE INTO kill_switch (id, active, reason) VALUES (1, 0, '');
                CREATE TABLE IF NOT EXISTS audit_log (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id TEXT NOT NULL,
                    timestamp TEXT NOT NULL,
                    stage TEXT NOT NULL,
                    actor TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    prev_hash TEXT NOT NULL,
                    hash TEXT NOT NULL
                );
                """
            )

    def set_kill_switch(self, active: bool, reason: str = "") -> dict[str, Any]:
        with self._connect() as conn:
            conn.execute("UPDATE kill_switch SET active = ?, reason = ? WHERE id = 1", (int(active), reason))
        return self.get_kill_switch()

    def get_kill_switch(self) -> dict[str, Any]:
        with self._connect() as conn:
            r = conn.execute("SELECT active, reason FROM kill_switch WHERE id = 1").fetchone()
            return {"active": bool(r["active"]), "reason": r["reason"]}

    def upsert_pr(
        self, pr_id: str, repo_id: str, status: ReviewStatus = ReviewStatus.PENDING, version: int = 1
    ) -> dict[str, Any]:
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO pull_requests (pr_id, repo_id, status, version) VALUES (?, ?, ?, ?) ON CONFLICT(pr_id) DO NOTHING",
                (pr_id, repo_id, status.value, version),
            )
            return self.get_pr(pr_id)

    def get_pr(self, pr_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            r = conn.execute("SELECT * FROM pull_requests WHERE pr_id = ?", (pr_id,)).fetchone()
            return dict(r) if r else None

    def get_idempotent(self, key: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            r = conn.execute("SELECT * FROM processed_events WHERE idempotency_key = ?", (key,)).fetchone()
            return dict(r) if r else None

    def mutate_pr(
        self, pr_id: str, expected_version: int, new_status: ReviewStatus, reasons: list[str]
    ) -> tuple[bool, str, dict[str, Any] | None]:
        if self.get_kill_switch()["active"]:
            return False, "KILL_SWITCH_ACTIVE", self.get_pr(pr_id)
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            r = conn.execute("SELECT status, version FROM pull_requests WHERE pr_id = ?", (pr_id,)).fetchone()
            if not r:
                conn.execute("ROLLBACK")
                return False, "PR_NOT_FOUND", None
            cur = int(r["version"])
            if cur != expected_version:
                conn.execute("ROLLBACK")
                return False, f"VERSION_CONFLICT_EXPECTED_{expected_version}_ACTUAL_{cur}", self.get_pr(pr_id)
            conn.execute(
                "UPDATE pull_requests SET status = ?, version = ?, reasons_json = ? WHERE pr_id = ?",
                (new_status.value, cur + 1, json.dumps(reasons), pr_id),
            )
            conn.execute("COMMIT")
            return True, "COMMITTED", self.get_pr(pr_id)

    def record_idempotent(self, key: str, run_id: str, pr_id: str, status: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO processed_events (idempotency_key, run_id, pr_id, status) VALUES (?, ?, ?, ?)",
                (key, run_id, pr_id, status),
            )

    def get_github_review(self, review_key: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM github_reviews WHERE review_key = ?", (review_key,)).fetchone()
            return dict(row) if row else None

    def record_github_review(
        self, review_key: str, run_id: str, review_id: str, html_url: str, status: str
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO github_reviews (review_key, run_id, review_id, html_url, status) "
                "VALUES (?, ?, ?, ?, ?)",
                (review_key, run_id, review_id, html_url, status),
            )

    def append_audit(self, run_id: str, stage: str, actor: str, payload: dict[str, Any]) -> AuditRecord:
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            last = conn.execute("SELECT seq, hash FROM audit_log ORDER BY seq DESC LIMIT 1").fetchone()
            prev_hash = str(last["hash"]) if last else "GENESIS"
            seq = (int(last["seq"]) + 1) if last else 1
            rec = AuditRecord(seq=seq, run_id=run_id, stage=stage, actor=actor, payload=payload, prev_hash=prev_hash, hash="")
            rec.hash = compute_hash(seq, run_id, rec.timestamp, stage, actor, payload, prev_hash)
            conn.execute(
                "INSERT INTO audit_log (seq, run_id, timestamp, stage, actor, payload_json, prev_hash, hash) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (seq, run_id, rec.timestamp, stage, actor, json.dumps(payload), prev_hash, rec.hash),
            )
            conn.execute("COMMIT")
            return rec

    def get_trace(self, run_id: str | None = None) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = (
                conn.execute("SELECT * FROM audit_log WHERE run_id = ? ORDER BY seq ASC", (run_id,)).fetchall()
                if run_id
                else conn.execute("SELECT * FROM audit_log ORDER BY seq ASC").fetchall()
            )
            return [{**dict(r), "payload": json.loads(r["payload_json"])} for r in rows]

    def verify_chain_proof(self) -> dict[str, Any]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM audit_log ORDER BY seq ASC").fetchall()
        prev, exp_seq = "GENESIS", 1
        for r in rows:
            seq = int(r["seq"])
            recomputed = compute_hash(
                seq, str(r["run_id"]), str(r["timestamp"]), str(r["stage"]), str(r["actor"]), json.loads(r["payload_json"]), str(r["prev_hash"])
            )
            if seq != exp_seq or str(r["prev_hash"]) != prev or recomputed != str(r["hash"]):
                return {"provably_intact": False, "failure_seq": seq}
            prev, exp_seq = str(r["hash"]), exp_seq + 1
        return {"provably_intact": True, "records_checked": len(rows), "head_hash": prev}