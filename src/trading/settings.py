"""Load operator-owned runtime and risk configuration."""

from __future__ import annotations

from datetime import time
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator


class ConfigModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class BrokerSettings(ConfigModel):
    adapter: str
    mcp_url: str
    agentic_account_number: str | None = None


class DataSettings(ConfigModel):
    poll_interval_seconds: int = Field(ge=5)
    quote_stale_seconds: int = Field(gt=0)


class AISettings(ConfigModel):
    model: str | None = None
    reasoning_effort: Literal["low", "medium", "high", "xhigh", "max", "ultra"] | None = None
    max_decision_latency_seconds: int = Field(gt=0, le=300)


class LoggingSettings(ConfigModel):
    level: str = "INFO"
    dir: Path = Path("var/logs")


class SystemSettings(ConfigModel):
    environment: Literal["paper", "live"]
    broker: BrokerSettings
    symbols: list[str]
    data: DataSettings
    ai: AISettings
    logging: LoggingSettings


class RiskSettings(ConfigModel):
    max_open_positions: int = Field(ge=0)
    max_trades_per_day: int = Field(ge=0)
    max_daily_loss_usd: float = Field(ge=0)
    max_trade_notional_usd: float = Field(gt=0)
    max_quote_age_seconds: int = Field(gt=0)
    min_entry_confidence: float = Field(default=0.75, ge=0, le=1)
    # When true, allowed_symbols is ignored and any equity ticker may pass the
    # symbol gate (still subject to notional, cash, and freshness caps).
    allow_any_symbol: bool = False
    allowed_symbols: list[str] = Field(default_factory=list)
    kill_switch_file: Path
    blackout_minutes_before_major_event: int = Field(ge=0)
    paper_stop_loss_pct: float = Field(gt=0, le=100)
    paper_take_profit_pct: float = Field(gt=0)
    # Stored on the paper row. Exits use the decision hold clock, stop, and target.
    # paper_flat_time is optional; null means equities are not EOD-flattened.
    paper_max_holding_minutes: int = Field(gt=0)
    paper_entry_end_time: time = time(12, 30)
    paper_flat_time: time | None = None
    paper_timezone: str = "America/Los_Angeles"

    @model_validator(mode="after")
    def validate_symbol_policy(self) -> RiskSettings:
        if not self.allow_any_symbol and not self.allowed_symbols:
            raise ValueError("allowed_symbols must be non-empty unless allow_any_symbol is true")
        return self


class ScheduledStrategySettings(ConfigModel):
    strategy_id: str
    symbol: str
    timezone: str = "America/Los_Angeles"
    start_time: time
    end_time: time
    fixed_interval_minutes: int = Field(gt=0, le=60)
    settle_seconds: int = Field(ge=0, le=60)
    weekdays: list[int] = Field(default_factory=lambda: [0, 1, 2, 3, 4])
    recent_bars: int = Field(ge=4, le=500)
    catch_up_grace_seconds: int = Field(ge=0, le=600)
    max_extra_chain_depth: int = Field(ge=0, le=20)
    max_invocations_per_day: int = Field(ge=1, le=200)

    @model_validator(mode="after")
    def validate_window(self) -> ScheduledStrategySettings:
        if self.end_time < self.start_time:
            raise ValueError("scheduled strategy end_time must not precede start_time")
        if any(day < 0 or day > 6 for day in self.weekdays):
            raise ValueError("weekdays must contain integers from 0 through 6")
        return self


class LiveSettings(ConfigModel):
    enabled: bool
    account_number: str
    # scalp: minute trigger, tight stop and target. hold: scheduled watchlist entries.
    strategy: Literal["scalp", "hold"] = "scalp"
    # Empty means the scheduled agent chooses the stock.
    symbol: str = "SPY"
    # New equity buys in these symbols are rejected. Exits of positions already held
    # are not blocked. Empty list leaves the gate unchanged.
    etf_symbols: list[str] = Field(default_factory=list)
    allow_any_symbol: bool = False
    timezone: str = "America/Los_Angeles"

    equity_enabled: bool
    # Largest single buy. None means no cap: a buy uses all cash above the reserve.
    max_equity_notional_usd: float | None = Field(default=None, gt=0, le=500)
    # Smallest buy that is placed. Robinhood itself rejects dollar-based fractional
    # orders under $1; user/config/live.yaml sets the working floor higher.
    min_equity_notional_usd: float = Field(default=1.0, ge=0)
    equity_stop_loss_pct: float = Field(gt=0, le=100)
    equity_take_profit_pct: float = Field(gt=0)
    # Hard screens when the universe is open — keep out pennies and untradeable spreads.
    min_equity_price: float = Field(default=5.0, gt=0)
    max_equity_price: float = Field(default=2500.0, gt=0)
    max_equity_spread_pct: float = Field(default=1.0, gt=0, le=100)

    options_enabled: bool
    max_option_premium_usd: float = Field(gt=0, le=500)
    max_option_entries_per_day: int = Field(ge=0, le=10)
    option_stop_loss_pct: float = Field(gt=0, lt=100)
    option_take_profit_pct: float = Field(gt=0)
    option_min_volume: int = Field(ge=0)
    option_max_spread_pct: float = Field(gt=0, le=100)
    option_min_delta: float = Field(ge=0, le=1)
    option_max_delta: float = Field(ge=0, le=1)

    max_open_positions: int = Field(ge=0, le=5)
    max_entries_per_day: int = Field(ge=0, le=20)
    # Option-dedicated ENTER slots; options consume these before the general pool.
    extra_option_entries_per_day: int = Field(default=0, ge=0, le=5)
    min_cash_reserve_usd: float = Field(ge=0)
    require_settled_cash: bool = True
    # Underlying bar age allowed at decision time (before option MCP hunt).
    max_quote_age_seconds: float = Field(default=180.0, gt=0, le=600)
    # Wall-clock budget for Codex+MCP option candidate selection.
    max_option_selection_seconds: float = Field(default=120.0, gt=0, le=600)

    entry_start_time: time
    entry_end_time: time
    option_flat_time: time
    # Null: equities are not force-flattened. Stop/target still apply.
    equity_flat_time: time | None = None
    # Regular session, in `timezone`. Fractional sells only execute inside it, so an
    # agent hold that ends outside it is handled at the next regular-session bar.
    regular_open_time: time = time(6, 30)
    regular_close_time: time = time(13, 0)
    # Trial. When an agent hold's first expected_hold_minutes ends, the agent is asked
    # once whether to keep holding and for how many more minutes. False sells there.
    hold_extend_enabled: bool = False

    order_verify_attempts: int = Field(ge=1, le=30)
    order_verify_delay_seconds: int = Field(ge=1, le=120)

    # --- broker-state trust -------------------------------------------------
    # The broker read goes through an LLM + MCP, so a single read is evidence, not
    # truth. Cash above this level is treated as the wrong account and discarded.
    max_plausible_cash_usd: float = Field(default=1000.0, gt=0)
    # Local position is closed as "broker absent" only after this many consecutive
    # plausible reads that all miss it, and only once it is older than the grace window
    # (a fill can take a moment to appear in positions).
    absence_confirmations: int = Field(default=2, ge=1, le=5)
    absence_grace_minutes: float = Field(default=15.0, ge=0, le=240)
    # Broker equity holdings with no local row are put under the normal stop/target
    # rules after this many consecutive reads, so nothing real is left unmanaged.
    adopt_untracked_equity: bool = True
    adopt_confirmations: int = Field(default=2, ge=1, le=5)
    adopt_min_notional_usd: float = Field(default=1.0, ge=0)

    @model_validator(mode="after")
    def validate_windows(self) -> LiveSettings:
        if self.entry_end_time < self.entry_start_time:
            raise ValueError("entry_end_time must not precede entry_start_time")
        if self.option_flat_time < self.entry_start_time:
            raise ValueError("option_flat_time must not precede entry_start_time")
        if self.equity_flat_time is not None and self.equity_flat_time < self.option_flat_time:
            raise ValueError("equity_flat_time must not precede option_flat_time")
        if self.option_max_delta < self.option_min_delta:
            raise ValueError("option_max_delta must not be below option_min_delta")
        if self.max_equity_price < self.min_equity_price:
            raise ValueError("max_equity_price must not be below min_equity_price")
        return self


class LaunchAgentSettings(ConfigModel):
    """LaunchAgent labels. Public defaults are generic; this machine may override them."""

    paper: str = "com.aitrading.paper"
    scheduled_codex: str = "com.aitrading.scheduled-codex"
    live: str = "com.aitrading.live"
    market_data: str = "com.aitrading.market-data"
    pre_market: str = "com.aitrading.pre-market"
    daily_learning: str = "com.aitrading.daily-learning"
    caffeinate: str = "com.aitrading.caffeinate"


class LearningAgentSettings(ConfigModel):
    timezone: str = "America/Los_Angeles"
    journal_dir: Path
    proposal_dir: Path
    changelog_file: Path
    obsidian_journal_dir: Path | None = None
    codex_timeout_seconds: int = Field(gt=0, le=1800)
    max_patch_bytes: int = Field(gt=0, le=10_000_000)
    production_changes_allowed: bool = False
    restart_daemons_on_apply: bool = True
    # File or directory prefixes that skip auto-apply. Production keeps this empty:
    # validated patches apply and activate; reasons go to user/learning/UPDATE_LOG.md.
    protected_paths: list[str] = Field(default_factory=list)
    # Append-only human-readable log of each production apply and its reason.
    update_log_file: Path = Path("user/learning/UPDATE_LOG.md")
    # Restore the previous files if the post-apply check on the live tree fails.
    rollback_on_failure: bool = True
    # How many past days of proposals are shown back to the agent as memory.
    history_days: int = Field(default=14, ge=0, le=60)
    # Replay lab: decision changes must be argued with replay evidence from these inputs.
    experiments_file: Path = Path("config/experiments.yaml")
    bars_file: Path = Path("var/live_bars.jsonl")
    experiment_dir: Path = Path("user/learning/experiments")
    # Durable multi-day research program owned by the daily learning agent.
    research_board_file: Path = Path("user/learning/research/board.json")
    research_max_active_goals: int = Field(default=3, ge=1, le=3)
    research_max_goal_calendar_days: int = Field(default=15, ge=3, le=31)
    workspace_paths: list[Path]


def _load_yaml(path: Path) -> dict:
    with path.open(encoding="utf-8") as handle:
        loaded = yaml.safe_load(handle)
    if not isinstance(loaded, dict):
        raise ValueError(f"{path} must contain a YAML object")
    return loaded


def personal_config_path(root: Path, name: str) -> Path:
    """Operator files live in user/config and are not part of the public tree.

    Lookup order: user/config/<name>, config/<name>, then config/<stem>.example.yaml.
    The example fallback lets a clean clone load settings and run tests before the
    operator copies the examples into user/config.
    """
    personal = root / "user" / "config" / name
    if personal.is_file():
        return personal
    shared = root / "config" / name
    if shared.is_file():
        return shared
    example_name = name.removesuffix(".yaml") + ".example.yaml"
    example = root / "config" / example_name
    if example.is_file():
        return example
    raise FileNotFoundError(
        f"Missing {personal}. Copy config/{example_name} to user/config/{name} and edit it."
    )


def load_settings(root: Path) -> tuple[SystemSettings, RiskSettings]:
    system = SystemSettings.model_validate(_load_yaml(root / "config/system.yaml"))
    risk = RiskSettings.model_validate(_load_yaml(root / "config/risk.yaml"))
    universe_path = root / "config/universe.yaml"
    if universe_path.exists():
        universe = _load_yaml(universe_path)
        symbols = universe.get("symbols")
        if isinstance(symbols, list) and symbols:
            # Universe is the operator-owned monitored set. system.yaml may still
            # list a fallback for environments without a universe file.
            system = system.model_copy(update={"symbols": [str(s).upper() for s in symbols]})
    return system, risk


def load_scheduled_settings(root: Path) -> ScheduledStrategySettings:
    return ScheduledStrategySettings.model_validate(
        _load_yaml(root / "config/scheduled_strategy.yaml")
    )


def load_live_settings(root: Path) -> LiveSettings:
    return LiveSettings.model_validate(_load_yaml(personal_config_path(root, "live.yaml")))


def load_learning_settings(root: Path) -> LearningAgentSettings:
    return LearningAgentSettings.model_validate(
        _load_yaml(personal_config_path(root, "learning_agent.yaml"))
    )


def load_launch_agent_settings(root: Path) -> LaunchAgentSettings:
    try:
        path = personal_config_path(root, "launch_agents.yaml")
    except FileNotFoundError:
        return LaunchAgentSettings()
    return LaunchAgentSettings.model_validate(_load_yaml(path))
