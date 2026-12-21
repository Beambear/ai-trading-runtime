"""Official Alpaca websocket market-data adapter."""

from __future__ import annotations

import json
import logging
import os
from datetime import UTC, datetime
from pathlib import Path

from trading.models import Bar
from trading.quotes import sanitize_top_of_book

# Drop IEX quotes that have not refreshed recently. Sparse single-exchange books
# otherwise stick to bars long after the real market has moved.
QUOTE_MAX_AGE_SECONDS = 90.0


class MarketDataConfigError(RuntimeError):
    pass


class StreamHealthAudit(logging.Handler):
    """Observe SDK failures without changing its connection/retry behavior."""

    def __init__(self, path: Path, feed: str, symbols: list[str]) -> None:
        super().__init__(logging.WARNING)
        self.path = path
        self.feed = feed
        self.symbols = symbols
        self.started_at: datetime | None = None
        self.failure_count = 0
        self.codes: set[str] = set()

    def _write(self, event_type: str, **fields: object) -> None:
        payload = {
            "event_type": event_type,
            "created_at": datetime.now(UTC).isoformat(),
            "provider": "alpaca",
            "feed": self.feed,
            "symbols": self.symbols,
            "pid": os.getpid(),
            **fields,
        }
        try:
            with self.path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(payload, separators=(",", ":")) + "\n")
        except OSError:
            # Telemetry must not interrupt market-data delivery or SDK retries.
            logging.getLogger(__name__).warning("market-data health audit write failed")

    def emit(self, record: logging.LogRecord) -> None:
        message = record.getMessage().lower()
        if "websocket" not in message:
            return
        code = (
            "CONNECTION_LIMIT_EXCEEDED"
            if "connection limit exceeded" in message
            else "WEBSOCKET_ERROR"
        )
        if self.started_at is None:
            self.started_at = datetime.now(UTC)
        self.failure_count += 1
        if code not in self.codes:
            self.codes.add(code)
            self._write(
                "MARKET_DATA_STREAM_FAILED",
                code=code,
                outage_started_at=self.started_at.isoformat(),
            )

    def bar_received(self, bar_timestamp: datetime) -> None:
        if self.started_at is None:
            return
        self._write(
            "MARKET_DATA_STREAM_RECOVERED",
            outage_started_at=self.started_at.isoformat(),
            elapsed_seconds=(datetime.now(UTC) - self.started_at).total_seconds(),
            failure_count=self.failure_count,
            failure_codes=sorted(self.codes),
            bar_timestamp=bar_timestamp.isoformat(),
        )
        self.started_at = None
        self.failure_count = 0
        self.codes.clear()


class JsonlBarWriter:
    def __init__(self, path: Path, heartbeat_path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        heartbeat_path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self.heartbeat_path = heartbeat_path

    def write(self, bar: Bar) -> None:
        encoded = bar.model_dump_json() + "\n"
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        self.heartbeat_path.write_text(
            json.dumps(
                {
                    "provider": "alpaca",
                    "symbol": bar.symbol,
                    "bar_timestamp": bar.timestamp.isoformat(),
                    "received_at": (bar.received_at or bar.timestamp).isoformat(),
                },
                separators=(",", ":"),
            )
            + "\n",
            encoding="utf-8",
        )


def alpaca_credentials() -> tuple[str, str]:
    key = os.environ.get("ALPACA_API_KEY")
    secret = os.environ.get("ALPACA_SECRET_KEY")
    if not key or not secret:
        raise MarketDataConfigError(
            "ALPACA_API_KEY and ALPACA_SECRET_KEY are required. "
            "Store them in macOS Keychain using scripts/store_alpaca_credentials.sh."
        )
    return key, secret


def run_alpaca_stream(
    symbols: list[str],
    output: Path,
    heartbeat: Path,
    *,
    feed_name: str = "iex",
) -> None:
    try:
        from alpaca.data.enums import DataFeed
        from alpaca.data.live import StockDataStream
    except ImportError as exc:
        raise MarketDataConfigError("alpaca-py is not installed; run uv sync") from exc

    key, secret = alpaca_credentials()
    feeds = {"iex": DataFeed.IEX, "sip": DataFeed.SIP}
    if feed_name not in feeds:
        raise MarketDataConfigError(f"unsupported Alpaca feed: {feed_name}")

    writer = JsonlBarWriter(output, heartbeat)
    health = StreamHealthAudit(output.with_suffix(".health.jsonl"), feed_name, symbols)
    stream = StockDataStream(key, secret, feed=feeds[feed_name])
    latest_quotes: dict[str, tuple[float, float, datetime]] = {}

    async def on_quote(value) -> None:
        bid = float(value.bid_price)
        ask = float(value.ask_price)
        if bid > 0 and ask > 0 and ask >= bid:
            latest_quotes[value.symbol] = (bid, ask, datetime.now(UTC))

    async def on_bar(value) -> None:
        received_at = datetime.now(UTC)
        close = float(value.close)
        bid = ask = None
        quote = latest_quotes.get(value.symbol)
        if quote is not None:
            quote_bid, quote_ask, quote_at = quote
            age = (received_at - quote_at).total_seconds()
            if age <= QUOTE_MAX_AGE_SECONDS:
                bid, ask = sanitize_top_of_book(quote_bid, quote_ask, close)
        writer.write(
            Bar(
                symbol=value.symbol,
                timestamp=value.timestamp,
                received_at=received_at,
                open=float(value.open),
                high=float(value.high),
                low=float(value.low),
                close=close,
                volume=float(value.volume),
                bid=bid,
                ask=ask,
            )
        )
        health.bar_received(value.timestamp)

    stream.subscribe_quotes(on_quote, *symbols)
    stream.subscribe_bars(on_bar, *symbols)
    sdk_logger = logging.getLogger("alpaca.data.live.websocket")
    sdk_logger.addHandler(health)
    try:
        stream.run()
    finally:
        sdk_logger.removeHandler(health)
        health.close()
