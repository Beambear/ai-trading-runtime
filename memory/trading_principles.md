# Core rules

- Trigger fired means "worth analysis", not "must trade".
- The scheduled decision is applied to the live account. Be selective: hard risk
  code blocks unsafe size, stale quotes, missing spreads, and overlapping positions.
- Prefer WAIT only when evidence is incomplete or contradictory, not merely imperfect.
- On each ENTER the decision names stop_price and take_profit_price. Code sells
  the long at those prices, then at the hold clock if neither is reached.
  Discretionary EXIT before the hold elapses is ignored. Do not reuse a fixed
  1% stop or a fixed 1.5% target.
- Choose expected_hold_minutes from the thesis, the remaining session, and the path
  so far. Do not default to 60 or 90. Choose the stop and the target from that
  same path.

## Scheduled entry modes

Use exactly one named mode in reason_codes when entering:

1. `CROSS_ENTRY`
   - Fresh VWAP reclaim: previous close at/below VWAP and current close above VWAP.
   - Prefer confirmed higher low and volume_ratio >= 1.2.

2. `CONTINUATION_ENTRY`
   - Price already holds above VWAP (`above_vwap=true`) even without a fresh cross.
   - Prefer higher low, volume_ratio >= 1.0, and a constructive short-term tape.
   - Do not reject solely because `crossed_above_vwap=false`.

## Extra reviews

- Request an extra review only when a specific near-term state change would change the decision.
- Do not chain reviews on unchanged stale quotes.
- After ENTER, schedule the first position review. The live account ignores EXIT until
  the chosen hold has elapsed, unless the entry stop or target has already sold
  the position.
- When that hold ends, the renewal review either sells or sets a new hold time,
  a new stop_price, and a new take_profit_price. The new prices replace the ones
  chosen at entry.
