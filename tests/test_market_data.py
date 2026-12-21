from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from pathlib import Path

import pytest

from trading.market_data import (
    JsonlBarWriter,
    MarketDataConfigError,
    StreamHealthAudit,
    alpaca_credentials,
    run_alpaca_stream,
)
from trading.models import Bar


def test_alpaca_credentials_are_required(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ALPACA_API_KEY", raising=False)
    monkeypatch.delenv("ALPACA_SECRET_KEY", raising=False)
    with pytest.raises(MarketDataConfigError):
        alpaca_credentials()


def test_jsonl_writer_persists_bar_and_heartbeat(tmp_path: Path) -> None:
    output = tmp_path / "bars.jsonl"
    heartbeat = tmp_path / "heartbeat.json"
    received_at = datetime.now(UTC)
    bar = Bar(
        symbol="SPY",
        timestamp=received_at,
        received_at=received_at,
        open=740,
        high=742,
        low=739,
        close=741,
        volume=100,
    )

    JsonlBarWriter(output, heartbeat).write(bar)

    assert Bar.model_validate_json(output.read_text(encoding="utf-8")) == bar
    status = json.loads(heartbeat.read_text(encoding="utf-8"))
    assert status["provider"] == "alpaca"
    assert status["symbol"] == "SPY"


def test_stream_health_groups_failures_and_records_bar_recovery(tmp_path: Path) -> None:
    path = tmp_path / "health.jsonl"
    audit = StreamHealthAudit(path, "iex", ["SPY"])

    def failure(message: str) -> None:
        audit.handle(logging.LogRecord("sdk", logging.ERROR, "", 0, message, (), None))

    audit.bar_received(datetime.now(UTC))
    assert not path.exists()
    for _ in range(3):
        failure("error during websocket communication: connection limit exceeded")
    failure("data websocket error, restarting connection: private diagnostic")
    failure("unrelated warning")
    audit.bar_received(datetime.now(UTC))
    audit.bar_received(datetime.now(UTC))

    events = [json.loads(line) for line in path.read_text().splitlines()]
    assert len(events) == 3
    assert events[0]["code"] == "CONNECTION_LIMIT_EXCEEDED"
    assert events[1]["code"] == "WEBSOCKET_ERROR"
    recovery = events[2]
    assert recovery["event_type"] == "MARKET_DATA_STREAM_RECOVERED"
    assert recovery["failure_count"] == 4
    assert recovery["failure_codes"] == ["CONNECTION_LIMIT_EXCEEDED", "WEBSOCKET_ERROR"]
    assert recovery["outage_started_at"] == events[0]["outage_started_at"]
    assert recovery["elapsed_seconds"] >= 0
    assert recovery["feed"] == "iex"
    assert recovery["symbols"] == ["SPY"]
    assert recovery["pid"] > 0
    assert "private diagnostic" not in path.read_text()

    failure("error during websocket communication: connection limit exceeded")
    assert audit.failure_count == 1
    assert len(path.read_text().splitlines()) == 4


def test_stream_health_write_failure_does_not_interrupt_delivery(tmp_path: Path) -> None:
    audit = StreamHealthAudit(tmp_path / "missing" / "health.jsonl", "iex", ["SPY"])
    audit.handle(logging.LogRecord("sdk", logging.ERROR, "", 0, "websocket error", (), None))
    audit.bar_received(datetime.now(UTC))


def test_stream_health_handler_is_removed_when_stream_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import alpaca.data.live

    class BrokenStream:
        def __init__(self, *args, **kwargs):
            pass

        def subscribe_quotes(self, *args):
            pass

        def subscribe_bars(self, *args):
            pass

        def run(self):
            logging.getLogger("alpaca.data.live.websocket").error(
                "error during websocket communication: connection limit exceeded"
            )
            raise RuntimeError("stream stopped")

    monkeypatch.setenv("ALPACA_API_KEY", "test")
    monkeypatch.setenv("ALPACA_SECRET_KEY", "test")
    monkeypatch.setattr(alpaca.data.live, "StockDataStream", BrokenStream)
    sdk_logger = logging.getLogger("alpaca.data.live.websocket")
    original_handlers = list(sdk_logger.handlers)
    with pytest.raises(RuntimeError, match="stream stopped"):
        run_alpaca_stream(["SPY"], tmp_path / "bars.jsonl", tmp_path / "heartbeat.json")
    assert sdk_logger.handlers == original_handlers
    event = json.loads((tmp_path / "bars.health.jsonl").read_text())
    assert event["code"] == "CONNECTION_LIMIT_EXCEEDED"
