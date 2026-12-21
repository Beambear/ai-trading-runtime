"""Failure classification, backoff, shared Codex cooldown, outage episodes, health."""

from __future__ import annotations

from pathlib import Path

import pytest

from trading.broker import BrokerError
from trading.codex_adapter import CodexAdapter, CodexError
from trading.health import HealthMonitor
from trading.resilience import (
    AUTH_REQUIRED,
    RATE_LIMITED,
    TRANSPORT,
    Backoff,
    BrokerLink,
    CodexCooldown,
    classify_failure,
)


def test_classify_failure() -> None:
    assert classify_failure("stream error: 429 Too Many Requests") == RATE_LIMITED
    assert classify_failure("x", code="RATE_LIMITED_COOLDOWN") == RATE_LIMITED
    assert classify_failure("Authorization server response missing required issuer") == (
        AUTH_REQUIRED
    )
    assert classify_failure("account 000000000 order 4015") == TRANSPORT
    assert classify_failure("Codex timed out after 90s") == "TIMEOUT"


def test_backoff_doubles_and_respects_class_floors() -> None:
    backoff = Backoff(base_seconds=60, max_seconds=1800)
    assert backoff.failure(0, TRANSPORT) == 60
    assert backoff.failure(0, TRANSPORT) == 120
    assert backoff.failure(0, RATE_LIMITED) == 300  # floor beats the 240 s step
    assert not backoff.ready(299)
    assert backoff.ready(300)
    assert backoff.failure(0, AUTH_REQUIRED) == 1800
    backoff.success()
    assert backoff.failure(0, TRANSPORT) == 60


def test_cooldown_escalates_and_expires(tmp_path: Path) -> None:
    clock = [1000.0]
    cooldown = CodexCooldown(tmp_path / "var" / "cd.json", now_fn=lambda: clock[0])
    assert cooldown.remaining() == 0
    assert cooldown.trip() == 60
    assert cooldown.remaining() == 60
    clock[0] += 61
    assert cooldown.remaining() == 0
    assert cooldown.trip() == 120  # second strike inside the window
    clock[0] += 4000
    assert cooldown.trip() == 60  # strikes decay with time


def test_adapter_refuses_to_spawn_codex_while_cooling_down(tmp_path: Path) -> None:
    cooldown = CodexCooldown(tmp_path / "cd.json")
    cooldown.trip()
    adapter = CodexAdapter(tmp_path, None, cooldown=cooldown)
    with pytest.raises(CodexError) as raised:
        adapter._run("p", tmp_path / "schema.json", allow_robinhood_mcp=False)
    assert raised.value.code == "RATE_LIMITED_COOLDOWN"


def test_adapter_trips_cooldown_on_429_and_exempts_critical_calls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess

    calls: list[list[str]] = []

    def fake_run(command, **kwargs):  # noqa: ANN001
        calls.append(command)
        return subprocess.CompletedProcess(
            command, 1, "", "ERROR: stream disconnected: 429 Too Many Requests\n" + "prompt " * 400
        )

    monkeypatch.setattr(subprocess, "run", fake_run)
    cooldown = CodexCooldown(tmp_path / "cd.json")
    adapter = CodexAdapter(tmp_path, None, cooldown=cooldown)
    with pytest.raises(CodexError) as first:
        adapter._run("p", tmp_path / "s.json", allow_robinhood_mcp=False)
    assert first.value.code == "RATE_LIMITED"
    assert "429" in str(first.value) and "prompt prompt" not in str(first.value)
    assert cooldown.remaining() > 0

    with pytest.raises(CodexError) as second:
        adapter._run("p", tmp_path / "s.json", allow_robinhood_mcp=False)
    assert second.value.code == "RATE_LIMITED_COOLDOWN"
    assert len(calls) == 1

    with pytest.raises(CodexError):  # order placement is never blocked by the breaker
        adapter._run("p", tmp_path / "s.json", allow_robinhood_mcp=True, critical=True)
    assert len(calls) == 2


def _link(read, events, clock, health=None):  # noqa: ANN001
    return BrokerLink(
        read,
        emit=lambda event, cid, payload: events.append((event, payload)),
        errors=(BrokerError,),
        health=health,
        now_fn=lambda: clock[0],
        ongoing_log_seconds=1800,
    )


def test_broker_link_backs_off_and_records_one_episode(tmp_path: Path) -> None:
    clock = [0.0]
    events: list[tuple[str, dict]] = []
    state = {"fail": True, "reads": 0}

    def read() -> dict:
        state["reads"] += 1
        if state["fail"]:
            raise BrokerError("MCP unavailable")
        return {"ok": True}

    health = HealthMonitor(tmp_path / "health", now_fn=lambda: clock[0])
    link = _link(read, events, clock, health)

    assert link.fetch(stage="reconcile", correlation_id="c") is None
    for _ in range(5):  # same instant: still backing off, no extra reads or rows
        clock[0] += 1
        assert link.fetch(stage="reconcile", correlation_id="c") is None
    assert state["reads"] == 1
    assert [e for e, _ in events] == ["LIVE_BROKER_OUTAGE_STARTED"]
    assert health.read("live_broker")["status"] == "DEGRADED"

    clock[0] += 3600
    link.fetch(stage="reconcile", correlation_id="c")  # fails again, logs "ongoing"
    assert [e for e, _ in events][-1] == "LIVE_BROKER_OUTAGE_ONGOING"

    state["fail"] = False
    clock[0] += 3600
    assert link.fetch(stage="reconcile", correlation_id="c") == {"ok": True}
    assert [e for e, _ in events][-1] == "LIVE_BROKER_RECOVERED"
    assert health.read("live_broker")["status"] == "OK"
    assert not link.in_outage


def test_auth_failure_marks_the_component_down(tmp_path: Path) -> None:
    clock = [0.0]
    events: list[tuple[str, dict]] = []

    def read() -> dict:
        raise BrokerError("Authorization server response missing required issuer")

    health = HealthMonitor(tmp_path / "health", now_fn=lambda: clock[0])
    link = _link(read, events, clock, health)
    link.fetch(stage="reconcile", correlation_id="c")
    assert health.read("live_broker")["status"] == "DOWN"
    assert events[0][1]["failure_class"] == AUTH_REQUIRED
    assert events[0][1]["retry_in_seconds"] == 1800


def test_health_alerts_only_on_transitions(tmp_path: Path) -> None:
    clock = [0.0]
    sent: list[tuple[str, str]] = []
    health = HealthMonitor(
        tmp_path / "health",
        alert_log=tmp_path / "alerts.log",
        notifier=lambda title, message: sent.append((title, message)),
        now_fn=lambda: clock[0],
    )
    assert health.update("ai", "OK") is True
    assert sent == []  # first OK is not news
    assert health.update("ai", "DEGRADED", "3 failures in a row") is True
    assert health.update("ai", "DEGRADED", "4 failures in a row") is False
    assert health.update("ai", "OK") is True
    assert [title for title, _ in sent] == ["AI Trading: ai DEGRADED", "AI Trading: ai OK"]
    lines = (tmp_path / "alerts.log").read_text().splitlines()
    assert len(lines) == 2 and "OK -> DEGRADED" in lines[0]
    with pytest.raises(ValueError):
        health.update("ai", "BROKEN")
    rows = health.snapshot(stale_after_seconds=10)
    assert rows[0]["component"] == "ai" and rows[0]["stale"] is False
    clock[0] += 60
    assert health.snapshot(stale_after_seconds=10)[0]["stale"] is True


def test_truncate_log_keeps_the_tail_on_whole_lines(tmp_path: Path) -> None:
    from trading.maintain import truncate_log

    log = tmp_path / "big.log"
    log.write_text("".join(f"line {i}\n" for i in range(1000)))
    freed = truncate_log(log, max_bytes=1000, keep_bytes=200)
    text = log.read_text()
    assert freed > 0 and len(text) <= 200
    assert text.endswith("line 999\n") and text.startswith("line ")
    assert truncate_log(log, max_bytes=1000, keep_bytes=200) == 0


def test_prune_audit_noise_keeps_real_events_and_one_outage_row_per_day(
    tmp_path: Path,
) -> None:
    from datetime import UTC, datetime

    from trading.maintain import prune_audit_noise
    from trading.store import AuditStore

    database = tmp_path / "t.db"
    store = AuditStore(database)
    rows = [
        ("LIVE_BROKER_UNAVAILABLE", "2026-09-01T10:00:00+00:00"),
        ("LIVE_BROKER_UNAVAILABLE", "2026-09-01T10:01:00+00:00"),
        ("LIVE_BROKER_UNAVAILABLE", "2026-09-02T10:00:00+00:00"),
        ("LIVE_BROKER_UNAVAILABLE", "2026-10-19T10:00:00+00:00"),  # recent: kept
        ("MARKET_SNAPSHOT", "2026-07-01T10:00:00+00:00"),
        ("MARKET_SNAPSHOT", "2026-10-19T10:00:00+00:00"),
        ("LIVE_ENTRY_FILLED", "2026-07-01T10:00:00+00:00"),  # old but real: never deleted
    ]
    for event, created in rows:
        store.connection.execute(
            "INSERT INTO audit_log(event_type, correlation_id, created_at, payload_json) "
            "VALUES (?, 'c', ?, '{}')",
            (event, created),
        )
    store.connection.commit()
    store.close()

    result = prune_audit_noise(
        database,
        now=datetime(2026, 10, 20, tzinfo=UTC),
        backup_to=tmp_path / "bk" / "t.db",
    )
    assert result["live_broker_unavailable_deleted"] == 1
    assert result["market_snapshot_deleted"] == 1
    assert (tmp_path / "bk" / "t.db").exists()
    store = AuditStore(database)
    counts = {
        row["event_type"]: row["n"]
        for row in store.connection.execute(
            "SELECT event_type, COUNT(*) n FROM audit_log GROUP BY event_type"
        )
    }
    assert counts == {
        "LIVE_BROKER_UNAVAILABLE": 3,
        "MARKET_SNAPSHOT": 1,
        "LIVE_ENTRY_FILLED": 1,
    }
    store.close()


def test_failure_tracker_degrades_after_a_run_and_recovers(tmp_path: Path) -> None:
    from trading.health import FailureTracker

    health = HealthMonitor(tmp_path / "health")
    tracker = FailureTracker(health, "ai_paper", threshold=3)
    tracker.success()
    tracker.failure("RATE_LIMITED", "429")
    tracker.failure("RATE_LIMITED", "429")
    assert health.read("ai_paper")["status"] == "OK"  # two failures are still noise
    tracker.failure("RATE_LIMITED", "429")
    record = health.read("ai_paper")
    assert record["status"] == "DEGRADED" and "3 consecutive" in record["detail"]
    tracker.success()
    assert health.read("ai_paper")["status"] == "OK"
