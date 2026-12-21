"""Failure handling shared by every daemon: classification, backoff, cooldown, outages.

Why this exists: when Robinhood OAuth expired, the live loop retried a ~60 s Codex+MCP
call on every bar. That produced ~2000 calls a day, 86 MB of identical audit rows, and
a 429 storm on the Codex account that the paper/scheduled decision calls share. Nothing
alerted anyone for six weeks. The pieces here make failure cheap, visible, and bounded.
"""

from __future__ import annotations

import json
import os
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from trading.health import HealthMonitor

RATE_LIMITED = "RATE_LIMITED"
AUTH_REQUIRED = "AUTH_REQUIRED"
TIMEOUT = "TIMEOUT"
IMPLAUSIBLE_STATE = "IMPLAUSIBLE_STATE"
TRANSPORT = "TRANSPORT"

_AUTH_PATTERN = re.compile(
    r"issuer|unauthori[sz]ed|\b401\b|oauth|not logged in|login required|token (?:expired|invalid)"
    r"|authentication",
    re.IGNORECASE,
)
_RATE_PATTERN = re.compile(r"\b429\b|too many requests|rate.?limit", re.IGNORECASE)


def classify_failure(text: str | None, code: str | None = None) -> str:
    """Map an error string (or an adapter code) to a coarse, actionable class."""
    if code in {"RATE_LIMITED", "RATE_LIMITED_COOLDOWN"}:
        return RATE_LIMITED
    if code == "AUTH_REQUIRED":
        return AUTH_REQUIRED
    if code == "TIMEOUT":
        return TIMEOUT
    value = text or ""
    if _RATE_PATTERN.search(value):
        return RATE_LIMITED
    if _AUTH_PATTERN.search(value):
        return AUTH_REQUIRED
    if "timed out" in value.lower():
        return TIMEOUT
    if "implausible" in value.lower():
        return IMPLAUSIBLE_STATE
    return TRANSPORT


@dataclass
class Backoff:
    """Exponential retry delay with per-class floors. Time is passed in for testability."""

    base_seconds: float = 60.0
    max_seconds: float = 1800.0
    floors: dict[str, float] = field(
        default_factory=lambda: {RATE_LIMITED: 300.0, AUTH_REQUIRED: 1800.0}
    )
    failures: int = 0
    next_attempt_at: float = 0.0

    def ready(self, now: float) -> bool:
        return now >= self.next_attempt_at

    def failure(self, now: float, failure_class: str = TRANSPORT) -> float:
        self.failures += 1
        delay = min(self.max_seconds, self.base_seconds * 2 ** (self.failures - 1))
        delay = min(self.max_seconds, max(delay, self.floors.get(failure_class, 0.0)))
        self.next_attempt_at = now + delay
        return delay

    def success(self) -> None:
        self.failures = 0
        self.next_attempt_at = 0.0


class CodexCooldown:
    """Cross-process circuit breaker for the shared Codex account.

    Paper, scheduled, live, pre-market and learning all spend one rate limit. When any
    of them sees a 429, all non-critical callers stop spawning `codex exec` until the
    cooldown ends. Order placement is exempt: a refused exit is worse than a slow one.
    """

    STRIKE_WINDOW_SECONDS = 1800.0
    BASE_SECONDS = 60.0
    MAX_SECONDS = 900.0

    def __init__(self, path: Path, *, now_fn: Callable[[], float] = time.time) -> None:
        self.path = path
        self.now_fn = now_fn

    def _read(self) -> dict[str, Any]:
        try:
            value = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return value if isinstance(value, dict) else {}

    def remaining(self) -> float:
        return max(0.0, float(self._read().get("until") or 0.0) - self.now_fn())

    def trip(self, reason: str = RATE_LIMITED) -> float:
        now = self.now_fn()
        state = self._read()
        recent = now - float(state.get("last_trip") or 0.0) < self.STRIKE_WINDOW_SECONDS
        strikes = int(state.get("strikes") or 0) + 1 if recent else 1
        duration = min(self.MAX_SECONDS, self.BASE_SECONDS * 2 ** (strikes - 1))
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(f".{os.getpid()}.tmp")
        tmp.write_text(
            json.dumps(
                {
                    "until": now + duration,
                    "last_trip": now,
                    "strikes": strikes,
                    "reason": reason,
                }
            ),
            encoding="utf-8",
        )
        tmp.replace(self.path)
        return duration


class BrokerLink:
    """The slow broker-state read, wrapped so an outage is one episode, not 2000 rows.

    - Retries obey `Backoff`, so a dead broker costs one call per backoff step.
    - The first failure emits LIVE_BROKER_OUTAGE_STARTED; later ones emit a periodic
      LIVE_BROKER_OUTAGE_ONGOING; recovery emits LIVE_BROKER_RECOVERED with the duration.
    - Every transition is mirrored to the health monitor, which can notify the operator.
    """

    def __init__(
        self,
        read: Callable[[], dict[str, Any]],
        *,
        emit: Callable[[str, str, dict[str, Any]], None],
        errors: tuple[type[BaseException], ...],
        health: HealthMonitor | None = None,
        component: str = "live_broker",
        backoff: Backoff | None = None,
        now_fn: Callable[[], float] = time.time,
        ongoing_log_seconds: float = 1800.0,
    ) -> None:
        self.read = read
        self.emit = emit
        self.errors = errors
        self.health = health
        self.component = component
        self.backoff = backoff or Backoff()
        self.now_fn = now_fn
        self.ongoing_log_seconds = ongoing_log_seconds
        self.outage_started_at: float | None = None
        self.last_logged_at: float = 0.0
        self.failures_in_episode = 0

    @property
    def in_outage(self) -> bool:
        return self.outage_started_at is not None

    def fetch(self, *, stage: str, correlation_id: str) -> dict[str, Any] | None:
        """Return a fresh state, or None when unavailable or still backing off."""
        now = self.now_fn()
        if not self.backoff.ready(now):
            return None
        try:
            state = self.read()
        except self.errors as exc:
            self._on_failure(now, exc, stage, correlation_id)
            return None
        self._on_success(now, correlation_id)
        return state

    def _on_failure(self, now: float, exc: BaseException, stage: str, correlation_id: str) -> None:
        text = str(exc)
        failure_class = classify_failure(text, getattr(exc, "code", None))
        delay = self.backoff.failure(now, failure_class)
        self.failures_in_episode += 1
        payload = {
            "failure_class": failure_class,
            "error": text[-400:],
            "stage": stage,
            "consecutive_failures": self.backoff.failures,
            "retry_in_seconds": delay,
        }
        if self.outage_started_at is None:
            self.outage_started_at = now
            self.last_logged_at = now
            self.emit("LIVE_BROKER_OUTAGE_STARTED", correlation_id, payload)
        elif now - self.last_logged_at >= self.ongoing_log_seconds:
            self.last_logged_at = now
            payload["outage_seconds"] = round(now - self.outage_started_at, 1)
            payload["failures_in_episode"] = self.failures_in_episode
            self.emit("LIVE_BROKER_OUTAGE_ONGOING", correlation_id, payload)
        if self.health is not None:
            status = "DOWN" if failure_class == AUTH_REQUIRED else "DEGRADED"
            self.health.update(
                self.component, status, f"{failure_class}: {text[-160:]}".replace("\n", " ")
            )

    def _on_success(self, now: float, correlation_id: str) -> None:
        if self.outage_started_at is not None:
            self.emit(
                "LIVE_BROKER_RECOVERED",
                correlation_id,
                {
                    "outage_seconds": round(now - self.outage_started_at, 1),
                    "failures_in_episode": self.failures_in_episode,
                },
            )
        self.outage_started_at = None
        self.failures_in_episode = 0
        self.backoff.success()
        if self.health is not None:
            self.health.update(self.component, "OK", "broker state read ok")
