"""Append-only SQLite audit store for triggers, decisions, risk, and paper fills."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel


class PaperPositionConflict(RuntimeError):
    """Raised when a symbol already has an open simulated position."""


SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_type TEXT NOT NULL,
    correlation_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    payload_json TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_audit_correlation
ON audit_log(correlation_id, id);

CREATE TABLE IF NOT EXISTS paper_positions (
    position_id TEXT PRIMARY KEY,
    symbol TEXT NOT NULL,
    quantity INTEGER NOT NULL,
    entry_price REAL NOT NULL,
    stop_price REAL NOT NULL,
    take_profit_price REAL NOT NULL,
    opened_at TEXT NOT NULL,
    max_holding_minutes INTEGER NOT NULL,
    exit_plan TEXT NOT NULL DEFAULT '',
    next_review_at TEXT,
    expected_hold_minutes INTEGER,
    status TEXT NOT NULL CHECK(status IN ('OPEN', 'CLOSED')),
    exit_price REAL,
    closed_at TEXT,
    exit_reason TEXT,
    realized_pnl REAL
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_one_open_paper_position_per_symbol
ON paper_positions(symbol) WHERE status = 'OPEN';

CREATE TABLE IF NOT EXISTS scheduled_invocations (
    invocation_id TEXT PRIMARY KEY,
    idempotency_key TEXT NOT NULL UNIQUE,
    strategy_id TEXT NOT NULL,
    symbol TEXT NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('FIXED', 'EXTRA')),
    chain_id TEXT NOT NULL,
    parent_id TEXT,
    depth INTEGER NOT NULL,
    due_at TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN (
        'PENDING', 'RUNNING', 'COMPLETED', 'FAILED', 'SKIPPED'
    )),
    created_at TEXT NOT NULL,
    started_at TEXT,
    completed_at TEXT,
    decision_json TEXT,
    error TEXT
);

CREATE INDEX IF NOT EXISTS idx_scheduled_due
ON scheduled_invocations(status, due_at);

-- Real-money positions, kept strictly separate from paper_positions so no query or
-- report can ever conflate simulated and live results.
CREATE TABLE IF NOT EXISTS live_positions (
    position_id TEXT PRIMARY KEY,
    instrument TEXT NOT NULL CHECK(instrument IN ('equity', 'option')),
    symbol TEXT NOT NULL,
    option_id TEXT,
    option_description TEXT,
    quantity REAL NOT NULL,
    entry_price REAL NOT NULL,
    entry_cost_usd REAL NOT NULL,
    stop_price REAL NOT NULL,
    take_profit_price REAL NOT NULL,
    opened_at TEXT NOT NULL,
    entry_order_id TEXT,
    protective_order_id TEXT,
    exit_plan TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL CHECK(status IN ('OPEN', 'CLOSED')),
    exit_price REAL,
    exit_proceeds_usd REAL,
    closed_at TEXT,
    exit_reason TEXT,
    exit_order_id TEXT,
    realized_pnl REAL
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_one_open_live_position
ON live_positions(symbol, instrument) WHERE status = 'OPEN';

-- One row per real order attempt, including rejections, so the audit trail is
-- reconstructable without trusting in-memory state.
CREATE TABLE IF NOT EXISTS live_orders (
    order_ref TEXT PRIMARY KEY,
    position_id TEXT,
    instrument TEXT NOT NULL,
    intent TEXT NOT NULL,
    submitted_at TEXT NOT NULL,
    order_id TEXT,
    state TEXT,
    filled_quantity REAL NOT NULL DEFAULT 0,
    average_price REAL NOT NULL DEFAULT 0,
    error TEXT,
    request_json TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_live_orders_submitted
ON live_orders(submitted_at);
"""


class AuditStore:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self.connection = sqlite3.connect(path)
        self.connection.row_factory = sqlite3.Row
        self.connection.execute("PRAGMA busy_timeout=5000")
        self.connection.executescript(SCHEMA)
        self._migrate_schema()

    def _migrate_schema(self) -> None:
        self.connection.execute("BEGIN IMMEDIATE")
        try:
            columns = {
                str(row["name"])
                for row in self.connection.execute("PRAGMA table_info(paper_positions)").fetchall()
            }
            if "exit_plan" not in columns:
                self.connection.execute(
                    "ALTER TABLE paper_positions ADD COLUMN exit_plan TEXT NOT NULL DEFAULT ''"
                )
            if "next_review_at" not in columns:
                self.connection.execute(
                    "ALTER TABLE paper_positions ADD COLUMN next_review_at TEXT"
                )
            if "expected_hold_minutes" not in columns:
                self.connection.execute(
                    "ALTER TABLE paper_positions ADD COLUMN expected_hold_minutes INTEGER"
                )
            live_columns = {
                str(row["name"])
                for row in self.connection.execute("PRAGMA table_info(live_positions)").fetchall()
            }
            # Hold-extension trial. hold_extend_minutes is NULL until the one review at
            # the first expiry; 0 means that review chose to sell.
            for name, kind in (
                ("hold_extend_minutes", "INTEGER"),
                ("hold_extend_decided_at", "TEXT"),
                ("hold_first_expiry_price", "REAL"),
                ("hold_extend_reason", "TEXT"),
            ):
                if name not in live_columns:
                    self.connection.execute(f"ALTER TABLE live_positions ADD COLUMN {name} {kind}")
            self.connection.commit()
        except Exception:
            self.connection.rollback()
            raise

    def close(self) -> None:
        self.connection.close()

    def __enter__(self) -> AuditStore:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def append(self, event_type: str, correlation_id: str, payload: Any) -> None:
        if isinstance(payload, BaseModel):
            serializable = payload.model_dump(mode="json")
        else:
            serializable = payload
        self.connection.execute(
            """
            INSERT INTO audit_log(event_type, correlation_id, created_at, payload_json)
            VALUES (?, ?, ?, ?)
            """,
            (
                event_type,
                correlation_id,
                datetime.now(UTC).isoformat(),
                json.dumps(serializable, separators=(",", ":"), sort_keys=True),
            ),
        )
        self.connection.commit()

    def count(self, event_type: str) -> int:
        row = self.connection.execute(
            "SELECT COUNT(*) FROM audit_log WHERE event_type = ?",
            (event_type,),
        ).fetchone()
        return int(row[0]) if row else 0

    def open_paper_position(self, position: dict[str, Any]) -> None:
        try:
            self.connection.execute(
                """
                INSERT INTO paper_positions(
                    position_id, symbol, quantity, entry_price, stop_price,
                    take_profit_price, opened_at, max_holding_minutes,
                    exit_plan, next_review_at, expected_hold_minutes, status
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'OPEN')
                """,
                (
                    position["position_id"],
                    position["symbol"],
                    position["quantity"],
                    position["entry_price"],
                    position["stop_price"],
                    position["take_profit_price"],
                    position["opened_at"],
                    position["max_holding_minutes"],
                    position.get("exit_plan", ""),
                    position.get("next_review_at"),
                    position.get("expected_hold_minutes"),
                ),
            )
        except sqlite3.IntegrityError as exc:
            existing = self.connection.execute(
                """
                SELECT position_id FROM paper_positions
                WHERE symbol=? AND status='OPEN'
                """,
                (position["symbol"],),
            ).fetchone()
            if existing is not None:
                raise PaperPositionConflict(str(existing["position_id"])) from exc
            raise
        self.connection.commit()

    def open_paper_positions(self) -> list[dict[str, Any]]:
        rows = self.connection.execute(
            """
            SELECT position_id, symbol, quantity, entry_price, stop_price,
                   take_profit_price, opened_at, max_holding_minutes,
                   exit_plan, next_review_at, expected_hold_minutes
            FROM paper_positions
            WHERE status = 'OPEN'
            ORDER BY opened_at
            """
        ).fetchall()
        return [dict(row) for row in rows]

    def close_paper_position(
        self,
        position_id: str,
        *,
        exit_price: float,
        closed_at: str,
        exit_reason: str,
        realized_pnl: float,
    ) -> None:
        cursor = self.connection.execute(
            """
            UPDATE paper_positions
            SET status='CLOSED', exit_price=?, closed_at=?, exit_reason=?, realized_pnl=?
            WHERE position_id=? AND status='OPEN'
            """,
            (exit_price, closed_at, exit_reason, realized_pnl, position_id),
        )
        if cursor.rowcount != 1:
            raise RuntimeError(f"paper position is not open: {position_id}")
        self.connection.commit()

    def paper_stats(self, utc_day: str) -> tuple[int, int, float]:
        open_row = self.connection.execute(
            "SELECT COUNT(*) FROM paper_positions WHERE status='OPEN'"
        ).fetchone()
        closed_row = self.connection.execute(
            """
            SELECT COUNT(*), COALESCE(SUM(realized_pnl), 0)
            FROM paper_positions
            WHERE status='CLOSED' AND substr(closed_at, 1, 10)=?
            """,
            (utc_day,),
        ).fetchone()
        return (
            int(open_row[0]) if open_row else 0,
            int(closed_row[0]) if closed_row else 0,
            float(closed_row[1]) if closed_row else 0.0,
        )

    # -- live (real money) ------------------------------------------------

    def record_live_order(
        self,
        *,
        order_ref: str,
        position_id: str | None,
        instrument: str,
        intent: str,
        submitted_at: str,
        request: Any,
        order_id: str | None = None,
        state: str | None = None,
        filled_quantity: float = 0.0,
        average_price: float = 0.0,
        error: str | None = None,
    ) -> None:
        self.connection.execute(
            """
            INSERT OR REPLACE INTO live_orders(
                order_ref, position_id, instrument, intent, submitted_at,
                order_id, state, filled_quantity, average_price, error, request_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                order_ref,
                position_id,
                instrument,
                intent,
                submitted_at,
                order_id,
                state,
                filled_quantity,
                average_price,
                error,
                json.dumps(request, sort_keys=True, default=str),
            ),
        )
        self.connection.commit()

    def open_live_position(self, position: dict[str, Any]) -> None:
        self.connection.execute(
            """
            INSERT INTO live_positions(
                position_id, instrument, symbol, option_id, option_description,
                quantity, entry_price, entry_cost_usd, stop_price, take_profit_price,
                opened_at, entry_order_id, protective_order_id, exit_plan, status
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'OPEN')
            """,
            (
                position["position_id"],
                position["instrument"],
                position["symbol"],
                position.get("option_id"),
                position.get("option_description"),
                position["quantity"],
                position["entry_price"],
                position["entry_cost_usd"],
                position["stop_price"],
                position["take_profit_price"],
                position["opened_at"],
                position.get("entry_order_id"),
                position.get("protective_order_id"),
                position.get("exit_plan", ""),
            ),
        )
        self.connection.commit()

    def open_live_positions(self) -> list[dict[str, Any]]:
        rows = self.connection.execute(
            """
            SELECT position_id, instrument, symbol, option_id, option_description,
                   quantity, entry_price, entry_cost_usd, stop_price, take_profit_price,
                   opened_at, entry_order_id, protective_order_id, exit_plan,
                   hold_extend_minutes, hold_extend_decided_at, hold_first_expiry_price,
                   hold_extend_reason
            FROM live_positions
            WHERE status = 'OPEN'
            ORDER BY opened_at
            """
        ).fetchall()
        return [dict(row) for row in rows]

    def set_live_hold_extension(
        self,
        position_id: str,
        *,
        minutes: int,
        decided_at: str,
        first_expiry_price: float | None,
        reason: str,
        stop_price: float | None = None,
        take_profit_price: float | None = None,
    ) -> bool:
        """Record the one extension review of an open position. A second call is a no-op."""
        if minutes > 0 and stop_price is not None and take_profit_price is not None:
            cursor = self.connection.execute(
                """
                UPDATE live_positions
                SET hold_extend_minutes=?, hold_extend_decided_at=?,
                    hold_first_expiry_price=?, hold_extend_reason=?,
                    stop_price=?, take_profit_price=?
                WHERE position_id=? AND status='OPEN' AND hold_extend_minutes IS NULL
                """,
                (
                    minutes,
                    decided_at,
                    first_expiry_price,
                    reason[:1000],
                    stop_price,
                    take_profit_price,
                    position_id,
                ),
            )
        else:
            cursor = self.connection.execute(
                """
                UPDATE live_positions
                SET hold_extend_minutes=?, hold_extend_decided_at=?,
                    hold_first_expiry_price=?, hold_extend_reason=?
                WHERE position_id=? AND status='OPEN' AND hold_extend_minutes IS NULL
                """,
                (minutes, decided_at, first_expiry_price, reason[:1000], position_id),
            )
        self.connection.commit()
        return cursor.rowcount == 1

    def set_live_protective_order(self, position_id: str, order_id: str | None) -> None:
        self.connection.execute(
            "UPDATE live_positions SET protective_order_id=? WHERE position_id=?",
            (order_id, position_id),
        )
        self.connection.commit()

    def reduce_live_position(
        self,
        position_id: str,
        *,
        quantity: float,
        entry_cost_usd: float,
    ) -> None:
        cursor = self.connection.execute(
            """
            UPDATE live_positions
            SET quantity=?, entry_cost_usd=?
            WHERE position_id=? AND status='OPEN'
            """,
            (quantity, entry_cost_usd, position_id),
        )
        if cursor.rowcount != 1:
            raise RuntimeError(f"live position is not open: {position_id}")
        self.connection.commit()

    def close_live_position(
        self,
        position_id: str,
        *,
        exit_price: float,
        exit_proceeds_usd: float,
        closed_at: str,
        exit_reason: str,
        exit_order_id: str | None,
        realized_pnl: float,
    ) -> None:
        cursor = self.connection.execute(
            """
            UPDATE live_positions
            SET status='CLOSED', exit_price=?, exit_proceeds_usd=?, closed_at=?,
                exit_reason=?, exit_order_id=?, realized_pnl=?
            WHERE position_id=? AND status='OPEN'
            """,
            (
                exit_price,
                exit_proceeds_usd,
                closed_at,
                exit_reason,
                exit_order_id,
                realized_pnl,
                position_id,
            ),
        )
        if cursor.rowcount != 1:
            raise RuntimeError(f"live position is not open: {position_id}")
        self.connection.commit()

    def live_stats(self, local_day: str) -> dict[str, Any]:
        """Entry counts and realized PnL for one local trading day.

        Entry counts drive the daily caps, so they count positions opened that day
        regardless of whether they are still open. Positions adopted from the broker
        are bookkeeping, not new entries, and must not spend the daily budget.
        """
        opened = self.connection.execute(
            """
            SELECT instrument, COUNT(*) AS n
            FROM live_positions
            WHERE substr(opened_at, 1, 10) = ?
              AND COALESCE(exit_plan, '') NOT LIKE 'ADOPTED_FROM_BROKER%'
            GROUP BY instrument
            """,
            (local_day,),
        ).fetchall()
        counts = {str(row["instrument"]): int(row["n"]) for row in opened}
        open_row = self.connection.execute(
            "SELECT COUNT(*) FROM live_positions WHERE status='OPEN'"
        ).fetchone()
        pnl_row = self.connection.execute(
            """
            SELECT COALESCE(SUM(realized_pnl), 0)
            FROM live_positions
            WHERE status='CLOSED' AND substr(closed_at, 1, 10) = ?
            """,
            (local_day,),
        ).fetchone()
        return {
            "open_positions": int(open_row[0]) if open_row else 0,
            "entries_today": sum(counts.values()),
            "option_entries_today": counts.get("option", 0),
            "equity_entries_today": counts.get("equity", 0),
            "realized_pnl_today": float(pnl_row[0]) if pnl_row else 0.0,
        }

    def enqueue_scheduled_invocation(
        self,
        *,
        invocation_id: str,
        idempotency_key: str,
        strategy_id: str,
        symbol: str,
        kind: str,
        chain_id: str,
        parent_id: str | None,
        depth: int,
        due_at: str,
        status: str = "PENDING",
        error: str | None = None,
    ) -> bool:
        cursor = self.connection.execute(
            """
            INSERT OR IGNORE INTO scheduled_invocations(
                invocation_id, idempotency_key, strategy_id, symbol, kind,
                chain_id, parent_id, depth, due_at, status, created_at, error
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                invocation_id,
                idempotency_key,
                strategy_id,
                symbol,
                kind,
                chain_id,
                parent_id,
                depth,
                due_at,
                status,
                datetime.now(UTC).isoformat(),
                error,
            ),
        )
        self.connection.commit()
        return cursor.rowcount == 1

    def recover_running_scheduled_invocations(self) -> int:
        cursor = self.connection.execute(
            """
            UPDATE scheduled_invocations
            SET status='PENDING', started_at=NULL, error='RECOVERED_AFTER_RESTART'
            WHERE status='RUNNING'
            """
        )
        self.connection.commit()
        return cursor.rowcount

    def skip_pending_scheduled_before(self, cutoff: str) -> int:
        cursor = self.connection.execute(
            """
            UPDATE scheduled_invocations
            SET status='SKIPPED', completed_at=?, error='MISSED_DUE_TIME'
            WHERE status='PENDING' AND due_at < ?
            """,
            (datetime.now(UTC).isoformat(), cutoff),
        )
        self.connection.commit()
        return cursor.rowcount

    def claim_due_scheduled_invocation(self, now: str) -> dict[str, Any] | None:
        self.connection.execute("BEGIN IMMEDIATE")
        try:
            row = self.connection.execute(
                """
                SELECT *
                FROM scheduled_invocations
                WHERE status='PENDING' AND due_at <= ?
                ORDER BY due_at, created_at
                LIMIT 1
                """,
                (now,),
            ).fetchone()
            if row is None:
                self.connection.commit()
                return None
            cursor = self.connection.execute(
                """
                UPDATE scheduled_invocations
                SET status='RUNNING', started_at=?
                WHERE invocation_id=? AND status='PENDING'
                """,
                (datetime.now(UTC).isoformat(), row["invocation_id"]),
            )
            self.connection.commit()
            return dict(row) if cursor.rowcount == 1 else None
        except Exception:
            self.connection.rollback()
            raise

    def finish_scheduled_invocation(
        self,
        invocation_id: str,
        *,
        status: str,
        decision: Any | None = None,
        error: str | None = None,
    ) -> None:
        if isinstance(decision, BaseModel):
            decision = decision.model_dump(mode="json")
        decision_json = (
            json.dumps(decision, separators=(",", ":"), sort_keys=True)
            if decision is not None
            else None
        )
        cursor = self.connection.execute(
            """
            UPDATE scheduled_invocations
            SET status=?, completed_at=?, decision_json=?, error=?
            WHERE invocation_id=? AND status='RUNNING'
            """,
            (
                status,
                datetime.now(UTC).isoformat(),
                decision_json,
                error,
                invocation_id,
            ),
        )
        if cursor.rowcount != 1:
            raise RuntimeError(f"scheduled invocation is not running: {invocation_id}")
        self.connection.commit()

    def next_pending_scheduled_due(self) -> str | None:
        row = self.connection.execute(
            """
            SELECT due_at
            FROM scheduled_invocations
            WHERE status='PENDING'
            ORDER BY due_at
            LIMIT 1
            """
        ).fetchone()
        return str(row[0]) if row else None

    def scheduled_invocation_count(self, start: str, end: str) -> int:
        row = self.connection.execute(
            """
            SELECT COUNT(*)
            FROM scheduled_invocations
            WHERE due_at >= ? AND due_at < ? AND status != 'SKIPPED'
            """,
            (start, end),
        ).fetchone()
        return int(row[0]) if row else 0

    def pending_scheduled_count(self) -> int:
        row = self.connection.execute(
            "SELECT COUNT(*) FROM scheduled_invocations WHERE status='PENDING'"
        ).fetchone()
        return int(row[0]) if row else 0

    def cancel_pending_extra_invocations(
        self,
        *,
        strategy_id: str,
        symbol: str,
        reason: str,
        except_invocation_id: str | None = None,
    ) -> int:
        params: list[Any] = [
            datetime.now(UTC).isoformat(),
            reason,
            strategy_id,
            symbol,
        ]
        clause = ""
        if except_invocation_id is not None:
            clause = " AND invocation_id != ?"
            params.append(except_invocation_id)
        cursor = self.connection.execute(
            f"""
            UPDATE scheduled_invocations
            SET status='SKIPPED', completed_at=?, error=?
            WHERE status='PENDING'
              AND kind='EXTRA'
              AND strategy_id=?
              AND symbol=?
              {clause}
            """,
            params,
        )
        self.connection.commit()
        return cursor.rowcount

    def triggered_snapshot(self, invocation_id: str) -> dict[str, Any] | None:
        row = self.connection.execute(
            """
            SELECT payload_json
            FROM audit_log
            WHERE event_type='TRIGGERED' AND correlation_id=?
            ORDER BY id DESC
            LIMIT 1
            """,
            (invocation_id,),
        ).fetchone()
        if row is None:
            return None
        payload = json.loads(row["payload_json"])
        snapshot = payload.get("snapshot")
        return snapshot if isinstance(snapshot, dict) else None
