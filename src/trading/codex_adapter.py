"""Safe subprocess adapter for Codex CLI.

Decision runs deliberately ignore user config, which prevents MCP tools from being
available. Robinhood MCP is only enabled in the explicit read-only health check.
"""

from __future__ import annotations

import json
import re
import subprocess
import tempfile
from datetime import datetime
from pathlib import Path

from trading.hold_policy import MAX_AGENT_HOLD_MINUTES, min_agent_hold_minutes
from trading.models import (
    HoldExtensionDecision,
    ScheduledTradingDecision,
    TradingDecision,
    TriggerEvent,
)
from trading.resilience import AUTH_REQUIRED, RATE_LIMITED, CodexCooldown, classify_failure
from trading.session import day_session_guidance


class CodexError(RuntimeError):
    def __init__(self, message: str, *, code: str = "CODEX_ERROR") -> None:
        super().__init__(message)
        self.code = code


_ERROR_LINE = re.compile(r"\berror\b|failed|denied|\b429\b|unauthori[sz]ed|refused", re.IGNORECASE)


def _failure_detail(stderr: str | None, stdout: str | None) -> str:
    """The informative part of a failed run.

    Codex echoes the whole prompt on stderr, so the raw tail is usually the prompt and
    hides the real cause. Prefer lines that actually look like errors.
    """
    text = stderr or stdout or ""
    hits = [line.strip() for line in text.splitlines() if _ERROR_LINE.search(line)]
    if hits:
        return " | ".join(hits[-4:])[-500:]
    return text[-500:]


def _context_moment(context: dict) -> datetime | None:
    raw = (context.get("invocation") or {}).get("actual_time")
    if not raw:
        return None
    try:
        return datetime.fromisoformat(str(raw))
    except ValueError:
        return None


def _guidance_block(guidance: dict | None) -> str:
    if not guidance:
        return (
            "Pre-market guidance: UNAVAILABLE. Do not ENTER — wait for the day "
            "session watchlist (risk will also reject)."
        )
    return (
        "Pre-market guidance (mandatory context for today):\n"
        f"{json.dumps(guidance, ensure_ascii=False, indent=2)}"
    )


class CodexAdapter:
    def __init__(
        self,
        root: Path,
        model: str | None,
        timeout_seconds: int = 90,
        *,
        reasoning_effort: str | None = None,
        cooldown: CodexCooldown | None = None,
    ) -> None:
        self.root = root
        self.model = model
        self.reasoning_effort = reasoning_effort
        self.timeout_seconds = timeout_seconds
        # All daemons share one Codex rate limit, so the breaker lives on disk.
        self.cooldown = cooldown or CodexCooldown(root / "var" / "codex_cooldown.json")

    def _run(
        self,
        prompt: str,
        schema: Path,
        *,
        allow_robinhood_mcp: bool,
        reasoning_effort: str | None = None,
        timeout_seconds: int | None = None,
        critical: bool = False,
    ) -> dict:
        if not critical:
            remaining = self.cooldown.remaining()
            if remaining > 0:
                raise CodexError(
                    f"Codex cooling down after a rate limit ({remaining:.0f}s left); not called",
                    code="RATE_LIMITED_COOLDOWN",
                )
        with tempfile.NamedTemporaryFile(
            mode="w+",
            prefix="codex-result-",
            suffix=".json",
            delete=False,
        ) as output:
            output_path = Path(output.name)

        command = [
            "codex",
            "exec",
            "--ephemeral",
            "--sandbox",
            "read-only",
            "--color",
            "never",
            "--cd",
            str(self.root),
            "--output-schema",
            str(schema),
            "--output-last-message",
            str(output_path),
        ]
        if self.model:
            command.extend(["--model", self.model])
        effort = reasoning_effort if reasoning_effort is not None else self.reasoning_effort
        if effort:
            command.extend(["-c", f"model_reasoning_effort={effort}"])
        if not allow_robinhood_mcp:
            command.append("--ignore-user-config")
        command.append(prompt)

        timeout = timeout_seconds if timeout_seconds is not None else self.timeout_seconds
        try:
            completed = subprocess.run(
                command,
                cwd=self.root,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
            if completed.returncode != 0:
                detail = _failure_detail(completed.stderr, completed.stdout)
                failure_class = classify_failure(detail)
                if failure_class == RATE_LIMITED:
                    self.cooldown.trip()
                    code = "RATE_LIMITED"
                elif failure_class == AUTH_REQUIRED:
                    code = "AUTH_REQUIRED"
                else:
                    code = "PROCESS_FAILED"
                raise CodexError(
                    f"Codex exited {completed.returncode}: {detail}",
                    code=code,
                )
            raw = output_path.read_text(encoding="utf-8").strip()
            if not raw:
                raise CodexError("Codex returned an empty final response", code="EMPTY_RESPONSE")
            value = json.loads(raw)
            if not isinstance(value, dict):
                raise CodexError(
                    "Codex response must be a JSON object", code="INVALID_RESPONSE_TYPE"
                )
            return value
        except subprocess.TimeoutExpired as exc:
            raise CodexError(f"Codex timed out after {timeout}s", code="TIMEOUT") from exc
        except json.JSONDecodeError as exc:
            raise CodexError(f"Codex returned invalid JSON: {exc}", code="INVALID_JSON") from exc
        finally:
            output_path.unlink(missing_ok=True)

    def decide(
        self,
        event: TriggerEvent,
        principles: str,
        *,
        pre_market_guidance: dict | None = None,
    ) -> TradingDecision:
        from datetime import UTC
        from zoneinfo import ZoneInfo

        guidance = pre_market_guidance
        if guidance is None:
            created = event.created_at
            if created.tzinfo is None:
                created = created.replace(tzinfo=UTC)
            local_day = created.astimezone(ZoneInfo("America/Los_Angeles")).date()
            guidance = day_session_guidance(self.root, local_day)
        prompt = f"""
You are the constrained decision component of a PAPER-TRADING system.
Do not call tools, browse, edit files, or execute commands. Analyze only the facts below.
An ENTER is a paper intent, never a real order. Prefer WAIT when evidence is incomplete.
Return JSON matching the supplied schema.

Rules:
- strategy_id and symbol must exactly match the event.
- Only BUY is allowed.
- quantity must be 1 for ENTER.
- For ENTER, set max_limit_price to snapshot ask when available, otherwise snapshot last.
  Never allow more than 0.2% slippage above that executable price.
- WAIT/REJECT must use null for side, quantity, and max_limit_price.
- confidence is calibrated, not rhetorical.
- This may be a historical replay. Evaluate freshness relative to event.created_at,
  not the wall-clock date of this Codex process.
- ENTER only if the symbol is on today's pre-market watchlist with focus equity or both
  (paper is equity-only; ignore option-only names). Follow news_summary, key_times,
  and rationale as advisory session guidance (not a hard time-stop).

{_guidance_block(guidance)}

Trading principles:
{principles[:4000]}

Trigger event:
{event.model_dump_json(indent=2)}
""".strip()
        payload = self._run(
            prompt,
            self.root / "schemas/trading_decision.schema.json",
            allow_robinhood_mcp=False,
        )
        try:
            return TradingDecision.model_validate(payload)
        except ValueError as exc:
            raise CodexError(f"Codex decision failed validation: {exc}") from exc

    def decide_scheduled(
        self,
        event: TriggerEvent,
        principles: str,
        context: dict,
    ) -> ScheduledTradingDecision:
        guidance = context.get("pre_market_guidance")
        hold_floor = min_agent_hold_minutes(_context_moment(context))
        prompt = f"""
You are the constrained decision component of a scheduled live-trading strategy.
Do not call tools, browse, edit files, or execute commands. Analyze only the supplied facts.
The same ENTER or EXIT is applied to the live account.
Prefer WAIT only when evidence is incomplete or contradictory.
Return JSON matching the supplied schema.

Trading rules:
- strategy_id and symbol must exactly match the event.
- Only ENTER symbols on the pre-market watchlist with focus equity or both
  (scheduled is equity-only). Use pre_market_guidance as mandatory session context
  (news, key times, rationale, focus). key_times are advisory, not hard exits.
- live_account is the real book. If live_account is present, open positions there
  decide whether you are flat or holding. paper_account is only a shadow record.
- When there is no open live position, choose ENTER, WAIT, or REJECT; never EXIT.
- When there is an open live position, choose EXIT, WAIT, or REJECT; never ENTER again.
- ENTER uses side=BUY and quantity=1.
- For ENTER, set max_limit_price to snapshot ask when available, otherwise snapshot last.
  Never allow more than 0.2% slippage above that executable price.
- EXIT uses side=SELL and quantity equal to the open position quantity.
- For EXIT, set max_limit_price to snapshot bid when available, otherwise snapshot last.
- EXIT means close the existing long paper position; it never opens a short position.
- WAIT/REJECT must use null for side, quantity, and max_limit_price.
- confidence is calibrated, not rhetorical. Entries may use confidence >= 0.65.
- The same ENTER or EXIT is applied to the live account: a fractional equity
  buy up to the live cash cap, or a sell of a position this agent opened.
  New ETF buys are rejected. Paper follows the same hold clock, stop, and target.
- Entry mode contract:
  * CROSS_ENTRY: fresh VWAP reclaim (`crossed_above_vwap=true`). Prefer higher low and
    volume_ratio >= 1.2.
  * CONTINUATION_ENTRY: price already holds above VWAP (`above_vwap=true`) even without a
    fresh cross. Prefer higher low and volume_ratio >= 1.0. Do not reject only because
    `crossed_above_vwap=false`.
  Include the chosen mode in reason_codes when deciding ENTER.

Extra invocation rules:
- next_extra_run.enabled decides whether one additional Codex review is useful.
- When enabled, delay_minutes must be an integer from 1 through 29.
- Request an extra review only for a specific near-term condition that may materially change
  the decision; state that condition in next_extra_run.reason.
- Do not request extras when the context freshness block already shows a stale or unchanged
  snapshot; set enabled=false instead.
- The extra review receives the same choice and may request one further review.
- When no extra review is useful, set enabled=false, delay_minutes=null, and explain briefly.
- Deterministic scheduler limits may decline or skip requests outside the configured window,
  caps, freshness gate, or overlapping-chain cancellation.
- ENTER must always set enabled=true for next_extra_run. Its delay is the first
  position-review time (not a hard max-hold timer), and reason must describe what
  the later agent should evaluate.
- expected_hold_minutes is REQUIRED on ENTER. Choose how long the thesis should
  be held, from {hold_floor} to {MAX_AGENT_HOLD_MINUTES} minutes (up to 48 hours).
  Do not default to 60 or 90. Use the thesis, the minutes left in the session, and
  the recent path. The live account holds at least {hold_floor} minutes and ignores
  EXIT before that. When the chosen time has passed, it sells. Overnight and
  multi-day holds are allowed. Do not plan a round trip of seconds or a few minutes.
  Paper uses this same timer.
- stop_price and take_profit_price are REQUIRED on ENTER, and must be null otherwise.
  They are absolute prices for this stock, not percentages, and not a fixed 1% or 1.5%.
  stop_price is where this thesis is wrong and the long is sold. It must sit below
  max_limit_price and below the current bid. take_profit_price is where the planned
  gain is taken and the long is sold. It must sit above max_limit_price and above
  the current ask. Choose both from the recent path, the spread, and the hold you
  just chose. Either price can sell before the hold ends. If neither is reached,
  the hold clock sells. Do not copy yesterday's levels or a round percentage.
- When holding an open position and choosing WAIT, normally schedule another review
  so a later agent can decide whether to EXIT.
- EXIT must set enabled=false, expected_hold_minutes=null, stop_price=null,
  and take_profit_price=null.
- If you cannot schedule a review before the configured paper flat time, prefer
  WAIT/REJECT on ENTER rather than opening a position with no follow-up.
  expected_hold_minutes is the live sell time; the review delay is only when to
  look again, and it may be sooner than the hold.

{_guidance_block(guidance if isinstance(guidance, dict) else None)}

Trading principles:
{principles[:4000]}

Scheduled invocation context:
{json.dumps(context, indent=2, sort_keys=True)}

Trigger event:
{event.model_dump_json(indent=2)}
""".strip()
        payload = self._run(
            prompt,
            self.root / "schemas/scheduled_trading_decision.schema.json",
            allow_robinhood_mcp=False,
        )
        try:
            return ScheduledTradingDecision.model_validate(payload)
        except ValueError as exc:
            raise CodexError(f"Scheduled Codex decision failed validation: {exc}") from exc

    def decide_hold_extension(self, context: dict, principles: str) -> HoldExtensionDecision:
        """One review when a live position's first holding period ends."""
        prompt = f"""
You are the constrained decision component of a real-money equity account.
Do not call tools, browse, edit files, or execute commands. Analyze only the supplied facts.
Return JSON matching the supplied schema.

A long stock position was bought earlier by the scheduled agent, which chose
position.first_hold_minutes, position.stop_price, and position.take_profit_price.
That holding time has just ended. Decide once whether to sell now or to keep
holding, and if you keep it, set a new holding time, a new stop, and a new target.

Rules:
- extend=false sells the whole position now at the market, near position.sell_price_now.
  Set expected_hold_minutes_extend, stop_price, and take_profit_price to null.
- extend=true keeps the position. Set expected_hold_minutes_extend to how many more
  minutes to hold, an integer from 1 to limits.max_extend_minutes. The clock starts now.
  Also set a new stop_price and a new take_profit_price for this renewed hold.
  They are absolute prices, chosen from the current path, not copied from entry
  and not a fixed percentage. stop_price must be below the current bid.
  take_profit_price must be above the current ask. These new prices replace the
  entry levels. Either one can sell the position before the new hold ends.
- This is the only review. When the new hold ends the position is sold. A later
  EXIT is ignored until that time ends.
- Sales execute only in the regular session, which ends in
  clock.minutes_until_regular_close minutes. An extension that ends after the close
  carries the position overnight; it is then sold at the first regular-session bar
  after the extension ends, at that session's price.
- position.entry_plan is what the buying agent wrote at entry. Judge whether the facts
  still support holding for the specific extra time you choose.
- pre_market_guidance in the context is today's session brief, or null when there is none.
- reason: one or two sentences naming the evidence you used.

Trading principles:
{principles[:4000]}

Position and market context:
{json.dumps(context, indent=2, sort_keys=True, default=str)}
""".strip()
        payload = self._run(
            prompt,
            self.root / "schemas/hold_extension_decision.schema.json",
            allow_robinhood_mcp=False,
        )
        try:
            return HoldExtensionDecision.model_validate(payload)
        except ValueError as exc:
            raise CodexError(f"Hold extension decision failed validation: {exc}") from exc

    def broker_account_state(self, account_number: str) -> dict:
        """Read live balances and positions for one agentic account.

        Read-only. The live runtime treats this as the authoritative position source
        instead of trusting locally persisted state.
        """
        prompt = f"""
Use only the robinhood-trading MCP server. This task is strictly READ-ONLY:
never call review_*, place_*, cancel_*, or exercise_* tools.

Target account_number: {account_number}

Steps:
1. get_accounts -> locate the entry whose account_number equals the target.
   Read agentic_allowed, option_level, unsettled_funds from it.
2. get_portfolio for the target account -> read cash and buying_power.buying_power.
3. get_equity_positions for the target account -> list nonzero positions.
4. get_option_positions for the target account -> list nonzero positions.
5. get_equity_orders and get_option_orders for the target account -> count orders
   whose state is still working (queued, unconfirmed, confirmed, partially_filled).

Return JSON matching the schema:
- ok=true only when every step above succeeded.
- account_number echoes the target exactly.
- Numeric fields are plain numbers, not strings. Use 0 when a value is absent.
- Empty arrays when there are no positions.
- error is null on success, otherwise a concise string naming the failing step.
""".strip()
        return self._run(
            prompt,
            self.root / "schemas/broker_account_state.schema.json",
            allow_robinhood_mcp=True,
        )

    def select_option_candidate(
        self,
        *,
        account_number: str,
        symbol: str,
        option_type: str,
        max_premium_usd: float,
        min_delta: float,
        max_delta: float,
        min_volume: int,
        max_spread_pct: float,
        timeout_seconds: int | None = None,
    ) -> dict:
        """Read-only: pick one liquid long option that fits the live risk screens."""
        prompt = f"""
Use only the robinhood-trading MCP server. READ-ONLY: never call review_*, place_*,
cancel_*, or exercise_*.

Pick ONE long {option_type} on {symbol} for account {account_number}.
Speed matters: at most 4 MCP tool calls. Do not narrate; return the schema ASAP.

Hard screens (all must pass):
- Prefer 0DTE (today Pacific) else nearest weekly.
- Ask premium * 100 <= {max_premium_usd}.
- Abs(delta) in [{min_delta}, {max_delta}].
- Volume >= {min_volume}.
- Spread pct <= {max_spread_pct}.
- Tradeable / open contract.

Fast path:
1. get_option_chains(underlying_symbol={symbol}) → pick expiration.
2. get_option_instruments for that expiration + type={option_type}.
3. get_option_quotes on a small shortlist near the delta band (avoid paging everything).
4. Return the single tightest-spread contract that passes screens.

Schema rules:
- ok=true only with a qualifying contract; then failure_items MUST be [].
- premium = ask per share (not *100). Cash ≈ premium * 100.
- spread_pct = (ask-bid)/mid*100 when mid>0.
- When ok=false: error is a short summary (often NO_CANDIDATE), and failure_items
  MUST list EVERY failed screen/step observed (may be multiple). Use codes:
  PREMIUM_ABOVE_CAP, DELTA_OUTSIDE_BAND, OPTION_TOO_ILLIQUID, OPTION_SPREAD_TOO_WIDE,
  NO_0DTE_OR_WEEKLY, NOT_TRADEABLE, CHAIN_UNAVAILABLE, NO_INSTRUMENTS,
  QUOTE_UNAVAILABLE, STALE_QUOTE, BUYING_POWER_INSUFFICIENT, PERMISSION_DENIED,
  MCP_ERROR, OTHER.
  Put concrete numbers in detail (e.g. "best ask=1.25 cash=125 budget={max_premium_usd}").
  Do NOT collapse multiple failures into a single vague NO_CANDIDATE without items.
""".strip()
        # Low effort + tighter timeout: candidate hunt is tool I/O bound, not reasoning.
        budget = timeout_seconds if timeout_seconds is not None else min(120, self.timeout_seconds)
        return self._run(
            prompt,
            self.root / "schemas/option_candidate.schema.json",
            allow_robinhood_mcp=True,
            reasoning_effort="low",
            timeout_seconds=budget,
        )

    def read_order_status(
        self,
        account_number: str,
        order_id: str,
        *,
        equity: bool,
    ) -> dict:
        """Read one already-placed order. This call must not place or cancel anything."""
        getter = "get_equity_orders" if equity else "get_option_orders"
        prompt = f"""
Use only the robinhood-trading MCP server. This is read-only.
Do not place, cancel, replace, or review any order.
Call {getter} for account_number {account_number} and locate order id {order_id}.
Return JSON matching the schema:
- ok=true only when that order was read back.
- order_id is {order_id} when found, otherwise null.
- state, filled_quantity, and average_price come from that read-back.
- error is null on success, otherwise a concise reason.
""".strip()
        return self._run(
            prompt,
            self.root / "schemas/order_result.schema.json",
            allow_robinhood_mcp=True,
            critical=True,
        )

    def place_order(self, prompt: str) -> dict:
        """Execute one pre-computed live order.

        This is the only entry point that can move real money. The prompt is built
        by trading.broker so Codex never chooses order parameters, and the result is
        validated against the order-result schema.
        """
        return self._run(
            prompt,
            self.root / "schemas/order_result.schema.json",
            allow_robinhood_mcp=True,
            critical=True,
        )

    def robinhood_health(self) -> dict:
        prompt = """
Use only the robinhood-trading MCP server. Call get_accounts exactly once.
This is read-only: do not review, place, cancel, exercise, or modify anything.
Return JSON matching the schema:
- ok=true only if get_accounts succeeded
- account_count is the number of accounts returned
- agentic_account_count is the count where agentic_allowed=true
- error is null on success, otherwise a concise string
Never return account numbers.
""".strip()
        return self._run(
            prompt,
            self.root / "schemas/robinhood_health.schema.json",
            allow_robinhood_mcp=True,
        )
