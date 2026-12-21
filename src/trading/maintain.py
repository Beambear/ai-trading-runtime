"""Retention for audit noise and daemon logs.

Repeated LIVE_BROKER_UNAVAILABLE rows and old MARKET_SNAPSHOT rows are pruned.
Real events (decisions, orders, fills, reconciles) are never touched here.
"""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

BATCH = 5000


def truncate_log(path: Path, *, max_bytes: int, keep_bytes: int) -> int:
    """Cut an oversized log in place, keeping its tail. Returns bytes freed.

    In place on purpose: launchd holds the file open for appending, so replacing the
    file would leave the daemon writing into an unlinked inode.
    """
    try:
        size = path.stat().st_size
    except OSError:
        return 0
    if size <= max_bytes:
        return 0
    with path.open("rb+") as handle:
        handle.seek(max(0, size - keep_bytes))
        tail = handle.read()
        newline = tail.find(b"\n")
        tail = tail[newline + 1 :] if newline >= 0 else tail
        handle.seek(0)
        handle.write(tail)
        handle.truncate(len(tail))
    return size - len(tail)


def rotate_logs(
    log_dir: Path, *, max_bytes: int = 50_000_000, keep_bytes: int = 1_000_000
) -> dict[str, int]:
    freed: dict[str, int] = {}
    for path in sorted(log_dir.glob("*.log")):
        released = truncate_log(path, max_bytes=max_bytes, keep_bytes=keep_bytes)
        if released:
            freed[path.name] = released
    return freed


def _delete_in_batches(connection: sqlite3.Connection, where: str, params: tuple) -> int:
    total = 0
    while True:
        cursor = connection.execute(
            f"DELETE FROM audit_log WHERE id IN "
            f"(SELECT id FROM audit_log WHERE {where} LIMIT {BATCH})",
            params,
        )
        connection.commit()
        total += cursor.rowcount
        if cursor.rowcount < BATCH:
            return total


def prune_audit_noise(
    database: Path,
    *,
    outage_noise_days: int = 7,
    snapshot_days: int = 45,
    now: datetime | None = None,
    backup_to: Path | None = None,
    vacuum: bool = False,
) -> dict[str, Any]:
    """Drop legacy per-bar outage rows and old per-minute snapshots.

    For LIVE_BROKER_UNAVAILABLE the first row of each day is kept as the record that an
    outage happened; new code writes outage *episodes* instead of per-bar rows.
    """
    if not database.exists():
        return {"status": "no_database"}
    moment = now or datetime.now(UTC)
    outage_cutoff = (moment - timedelta(days=outage_noise_days)).isoformat()
    snapshot_cutoff = (moment - timedelta(days=snapshot_days)).isoformat()
    connection = sqlite3.connect(database, timeout=30)
    try:
        connection.execute("PRAGMA busy_timeout=30000")
        if backup_to is not None:
            backup_to.parent.mkdir(parents=True, exist_ok=True)
            target = sqlite3.connect(backup_to)
            try:
                connection.backup(target)
            finally:
                target.close()
        outage_deleted = _delete_in_batches(
            connection,
            "event_type='LIVE_BROKER_UNAVAILABLE' AND created_at < ? AND id NOT IN ("
            "SELECT MIN(id) FROM audit_log WHERE event_type='LIVE_BROKER_UNAVAILABLE' "
            "GROUP BY substr(created_at, 1, 10))",
            (outage_cutoff,),
        )
        snapshot_deleted = _delete_in_batches(
            connection,
            "event_type='MARKET_SNAPSHOT' AND created_at < ?",
            (snapshot_cutoff,),
        )
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        if vacuum:
            connection.execute("VACUUM")
    finally:
        connection.close()
    return {
        "status": "ok",
        "live_broker_unavailable_deleted": outage_deleted,
        "market_snapshot_deleted": snapshot_deleted,
        "backup": str(backup_to) if backup_to else None,
        "vacuumed": vacuum,
    }
