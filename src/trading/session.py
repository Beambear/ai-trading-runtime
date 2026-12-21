"""Day-scoped trading session: pre-market watchlist shared by all lanes."""

from __future__ import annotations

import json
import re
from datetime import date, datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

TICKER_RE = re.compile(r"^[A-Z][A-Z0-9.\-]{0,9}$")
MIN_WATCHLIST = 2
MAX_WATCHLIST = 6
# Live positions carried into the day are added on top of the agent's picks and do
# not count toward MAX_WATCHLIST. Bounded by the live open-position ceiling.
MAX_HELD_WATCHLIST = 5
HELD_NOTE = "隔夜持仓，自动加入，不占名额"
WatchFocus = Literal["equity", "option", "both"]
InstrumentKind = Literal["equity", "option"]
SESSION_STATUSES = frozenset({"ready", "fallback", "failed"})
_FALLBACK_PAD = ["AAPL", "MSFT", "NVDA", "AMD", "AMZN", "META"]
_FALLBACK_BLOCKED = frozenset({"SPY", "QQQ", "IWM", "DIA", "XLK", "XLF", "SMH"})


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class KeyTime(StrictModel):
    at: str = Field(max_length=40)
    label: str = Field(max_length=300)


class ScriptStrategyStub(StrictModel):
    enabled: bool = False
    name: str | None = Field(default=None, max_length=120)
    notes: str = Field(default="reserved; not executed yet", max_length=1000)


class WatchlistEntry(StrictModel):
    """One day-session name with instrument focus from the pre-market agent."""

    symbol: str = Field(min_length=1, max_length=10)
    focus: WatchFocus = "both"
    note: str = Field(default="", max_length=300)
    # A live position carried into this day. Outside the pick limit.
    held: bool = False

    @field_validator("symbol", mode="before")
    @classmethod
    def normalize_symbol(cls, value: Any) -> str:
        symbol = str(value).strip().upper()
        if not TICKER_RE.match(symbol):
            raise ValueError(f"invalid ticker: {value!r}")
        return symbol

    def allows(self, instrument: InstrumentKind) -> bool:
        if self.focus == "both":
            return True
        return self.focus == instrument


def _coerce_watch_entry(item: Any) -> WatchlistEntry | None:
    if isinstance(item, WatchlistEntry):
        return item
    if isinstance(item, str):
        symbol = item.strip().upper()
        if not TICKER_RE.match(symbol):
            return None
        return WatchlistEntry(symbol=symbol, focus="both")
    if isinstance(item, dict):
        try:
            return WatchlistEntry.model_validate(item)
        except ValueError:
            return None
    return None


class DaySession(StrictModel):
    trading_day: str
    timezone: str = "America/Los_Angeles"
    generated_at: str
    status: Literal["ready", "fallback", "failed"]
    # At most MAX_WATCHLIST picks, plus at most MAX_HELD_WATCHLIST held positions.
    watchlist: list[WatchlistEntry] = Field(default_factory=list)
    key_times: list[KeyTime] = Field(default_factory=list, max_length=20)
    news_summary: str = Field(default="", max_length=4000)
    script_strategy: ScriptStrategyStub = Field(default_factory=ScriptStrategyStub)
    rationale: str = Field(default="", max_length=2000)

    @field_validator("watchlist", mode="before")
    @classmethod
    def normalize_watchlist(cls, value: Any) -> list[WatchlistEntry]:
        if value is None:
            return []
        if not isinstance(value, list):
            raise ValueError("watchlist must be a list")
        cleaned: list[WatchlistEntry] = []
        seen: set[str] = set()
        picks = 0
        held = 0
        for item in value:
            entry = _coerce_watch_entry(item)
            if entry is None or entry.symbol in seen:
                continue
            if entry.held:
                if held >= MAX_HELD_WATCHLIST:
                    continue
                held += 1
            else:
                if picks >= MAX_WATCHLIST:
                    continue
                picks += 1
            seen.add(entry.symbol)
            cleaned.append(entry)
        return cleaned

    @model_validator(mode="after")
    def validate_ready_watchlist(self) -> DaySession:
        if self.status in {"ready", "fallback"} and len(self.watchlist) < MIN_WATCHLIST:
            raise ValueError(
                f"{self.status} session requires at least {MIN_WATCHLIST} watchlist symbols"
            )
        return self

    def symbols(self) -> list[str]:
        return [entry.symbol for entry in self.watchlist]

    def entry_for(self, symbol: str) -> WatchlistEntry | None:
        target = symbol.upper()
        for entry in self.watchlist:
            if entry.symbol == target:
                return entry
        return None


def session_dir(root: Path) -> Path:
    return root / "var" / "daily_session"


def session_path(root: Path, trading_day: date | str) -> Path:
    day = trading_day if isinstance(trading_day, str) else trading_day.isoformat()
    return session_dir(root) / f"{day}.json"


def current_session_path(root: Path) -> Path:
    return session_dir(root) / "current.json"


def load_day_session(root: Path, trading_day: date | str | None = None) -> DaySession | None:
    """Load the day session. Prefer dated file; fall back to current.json if day matches."""
    if trading_day is None:
        path = current_session_path(root)
        if not path.exists():
            return None
        try:
            return DaySession.model_validate_json(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, json.JSONDecodeError):
            return None

    day = trading_day if isinstance(trading_day, str) else trading_day.isoformat()
    path = session_path(root, day)
    if path.exists():
        try:
            return DaySession.model_validate_json(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, json.JSONDecodeError):
            return None
    current = load_day_session(root, None)
    if current is not None and current.trading_day == day:
        return current
    return None


def load_day_watch_entries(
    root: Path, trading_day: date | str | None = None
) -> list[WatchlistEntry] | None:
    session = load_day_session(root, trading_day)
    if session is None:
        return None
    if session.status not in {"ready", "fallback"}:
        return None
    if len(session.watchlist) < MIN_WATCHLIST:
        return None
    return list(session.watchlist)


def load_day_watchlist(
    root: Path,
    trading_day: date | str | None = None,
    *,
    instrument: InstrumentKind | None = None,
) -> list[str] | None:
    """Return symbols when session is ready/fallback with ≥2 names; else None.

    When ``instrument`` is set, only names whose focus allows that instrument
    are returned (empty list if none match — distinct from missing session).
    """
    entries = load_day_watch_entries(root, trading_day)
    if entries is None:
        return None
    if instrument is None:
        return [entry.symbol for entry in entries]
    return [entry.symbol for entry in entries if entry.allows(instrument)]


def format_watch_label(entry: WatchlistEntry) -> str:
    """Compact display: SPY(both), NVDA(equity), QQQ(option), AMD(equity,held)."""
    return f"{entry.symbol}({entry.focus}{',held' if entry.held else ''})"


def with_held_positions(session: DaySession, symbols: list[str]) -> DaySession:
    """Put live positions carried into the day on its watchlist, outside the pick limit.

    Without this the feed does not subscribe to a held name the agent did not pick,
    and nothing downstream can price it. A held name the agent also picked keeps its
    focus and note but stops counting as a pick.
    """
    wanted: list[str] = []
    for raw in symbols:
        symbol = str(raw).strip().upper()
        if TICKER_RE.match(symbol) and symbol not in wanted:
            wanted.append(symbol)
    if not wanted:
        return session
    entries = [
        entry.model_copy(update={"held": True}) if entry.symbol in wanted else entry
        for entry in session.watchlist
    ]
    present = {entry.symbol for entry in entries}
    entries.extend(
        WatchlistEntry(symbol=symbol, focus="equity", note=HELD_NOTE, held=True)
        for symbol in wanted
        if symbol not in present
    )
    return DaySession.model_validate({**session.model_dump(), "watchlist": entries})


def day_session_public(
    root: Path,
    trading_day: date | str | None = None,
) -> dict[str, Any] | None:
    """Canonical day-session payload for status scripts, learning, and dashboards.

    Always includes focus-tagged watchlist entries. Returns None when missing
    or not ready/fallback.
    """
    session = load_day_session(root, trading_day)
    if session is None or session.status not in {"ready", "fallback"}:
        return None
    if len(session.watchlist) < MIN_WATCHLIST:
        return None
    return {
        "trading_day": session.trading_day,
        "timezone": session.timezone,
        "generated_at": session.generated_at,
        "status": session.status,
        "watchlist": [entry.model_dump() for entry in session.watchlist],
        "labels": [format_watch_label(entry) for entry in session.watchlist],
        "symbols": session.symbols(),
        "equity_symbols": [e.symbol for e in session.watchlist if e.allows("equity")],
        "option_symbols": [e.symbol for e in session.watchlist if e.allows("option")],
        "key_times": [item.model_dump() for item in session.key_times],
        "news_summary": session.news_summary,
        "rationale": session.rationale,
        "script_strategy": session.script_strategy.model_dump(),
    }


def format_watchlist_line(entries: list[WatchlistEntry] | None) -> str:
    """Human line for dashboards: `SPY(both), NVDA(equity)`."""
    if not entries:
        return ""
    return ", ".join(format_watch_label(entry) for entry in entries)


def write_day_session(root: Path, session: DaySession) -> Path:
    """Atomically write dated session and current.json pointer."""
    directory = session_dir(root)
    directory.mkdir(parents=True, exist_ok=True)
    target = session_path(root, session.trading_day)
    payload = session.model_dump_json(indent=2) + "\n"
    tmp = target.with_suffix(".tmp")
    tmp.write_text(payload, encoding="utf-8")
    tmp.replace(target)
    current = current_session_path(root)
    current_tmp = current.with_suffix(".tmp")
    current_tmp.write_text(payload, encoding="utf-8")
    current_tmp.replace(current)
    return target


def fallback_watchlist(
    seed_symbols: list[str],
    *,
    max_symbols: int = MAX_WATCHLIST,
    min_symbols: int = MIN_WATCHLIST,
) -> list[WatchlistEntry]:
    """Safe default entries from universe seed. Banned ETF buys are left out."""
    symbols: list[str] = []
    seen: set[str] = set()
    ordered: list[str] = []
    upper = [
        str(s).strip().upper()
        for s in seed_symbols
        if str(s).strip() and str(s).strip().upper() not in _FALLBACK_BLOCKED
    ]
    ordered.extend(upper)
    ordered.extend(s for s in _FALLBACK_PAD if s not in ordered)
    for symbol in ordered:
        if not TICKER_RE.match(symbol) or symbol in seen or symbol in _FALLBACK_BLOCKED:
            continue
        seen.add(symbol)
        symbols.append(symbol)
        if len(symbols) >= max_symbols:
            break
    while len(symbols) < min_symbols:
        for pad in _FALLBACK_PAD:
            if pad not in seen and pad not in _FALLBACK_BLOCKED:
                seen.add(pad)
                symbols.append(pad)
                break
        else:
            break
    entries: list[WatchlistEntry] = []
    for symbol in symbols:
        focus: WatchFocus = "both" if symbol in {"SPY", "QQQ", "IWM", "DIA"} else "equity"
        entries.append(
            WatchlistEntry(
                symbol=symbol,
                focus=focus,
                note="fallback from universe",
            )
        )
    return entries


def entry_watchlist_reasons(
    root: Path,
    symbol: str,
    *,
    instrument: InstrumentKind = "equity",
    trading_day: date | str | None = None,
) -> list[str]:
    """Hard ENTER gate codes for paper/live. Empty list means allowed."""
    entries = load_day_watch_entries(root, trading_day)
    if entries is None:
        return ["NO_DAY_SESSION"]
    match = next((entry for entry in entries if entry.symbol == symbol.upper()), None)
    if match is None:
        return ["NOT_IN_DAY_WATCHLIST"]
    if not match.allows(instrument):
        return ["WATCHLIST_FOCUS_MISMATCH"]
    return []


def feed_symbols_for_today(
    root: Path,
    *,
    seed_symbols: list[str],
    trading_day: date | None = None,
) -> list[str]:
    """Symbols market-data should subscribe to: day watchlist when present, else seed."""
    day = trading_day
    if day is None:
        session = load_day_session(root, None)
        if (
            session is not None
            and session.status in {"ready", "fallback"}
            and len(session.watchlist) >= MIN_WATCHLIST
        ):
            return session.symbols()
        return [str(s).upper() for s in seed_symbols]
    watchlist = load_day_watchlist(root, day)
    if watchlist:
        return watchlist
    return [str(s).upper() for s in seed_symbols]


def day_session_guidance(
    root: Path,
    trading_day: date | str | None = None,
) -> dict[str, Any] | None:
    """Structured pre-market brief for downstream Codex agents. None if unavailable."""
    public = day_session_public(root, trading_day)
    if public is None:
        return None
    return {
        **public,
        "instructions": [
            "Each watchlist item has focus=equity|option|both.",
            "Paper and scheduled are equity-only: use focus equity or both.",
            "Live equity ENTER only for focus equity or both; live option ENTER only "
            "for focus option or both.",
            "Treat key_times as advisory session markers, not hard exit timers.",
            "script_strategy is advisory only and is not executed by the runtime.",
            "Respect hard risk: stop-loss, take-profit, paper/live flat times.",
        ],
    }


def iso_now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")
