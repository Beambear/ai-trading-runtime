"""Component health with operator alerts.

Each component (live broker link, AI decisions, ...) owns one small JSON file under
`var/health/`, so separate daemons never race on a shared file. A status *change* is
appended to `var/logs/alerts.log` and handed to an optional notifier. `OK` heartbeats
are throttled so a healthy loop does not rewrite the file every bar.
"""

from __future__ import annotations

import json
import subprocess
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

STATUSES = ("OK", "DEGRADED", "DOWN")
Notifier = Callable[[str, str], None]


def macos_notifier(title: str, message: str) -> None:
    """Best-effort desktop notification; never raises."""
    script = f"display notification {json.dumps(message[:240])} with title {json.dumps(title)}"
    try:
        subprocess.run(["osascript", "-e", script], timeout=10, check=False, capture_output=True)
    except (OSError, subprocess.SubprocessError):
        pass


class HealthMonitor:
    def __init__(
        self,
        directory: Path,
        *,
        alert_log: Path | None = None,
        notifier: Notifier | None = None,
        now_fn: Callable[[], float] = time.time,
        heartbeat_seconds: float = 300.0,
    ) -> None:
        self.directory = directory
        self.alert_log = alert_log
        self.notifier = notifier
        self.now_fn = now_fn
        self.heartbeat_seconds = heartbeat_seconds

    def _path(self, component: str) -> Path:
        return self.directory / f"{component}.json"

    def read(self, component: str) -> dict[str, Any] | None:
        try:
            value = json.loads(self._path(component).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return value if isinstance(value, dict) else None

    def update(self, component: str, status: str, detail: str = "") -> bool:
        """Record a status. Returns True when it differs from the previous one."""
        if status not in STATUSES:
            raise ValueError(f"unknown health status {status!r}")
        now = self.now_fn()
        previous = self.read(component)
        changed = previous is None or previous.get("status") != status
        if not changed and previous is not None:
            if status == "OK" and now - float(previous.get("updated_at", 0.0)) < (
                self.heartbeat_seconds
            ):
                return False
            since = previous.get("since", now)
        else:
            since = now
        record = {
            "component": component,
            "status": status,
            "detail": detail[:400],
            "since": since,
            "updated_at": now,
        }
        self.directory.mkdir(parents=True, exist_ok=True)
        tmp = self._path(component).with_suffix(".tmp")
        tmp.write_text(json.dumps(record), encoding="utf-8")
        tmp.replace(self._path(component))
        # The first-ever OK is not news; every other transition is.
        if changed and not (previous is None and status == "OK"):
            self._announce(component, status, detail, previous)
        return changed

    def _announce(
        self, component: str, status: str, detail: str, previous: dict[str, Any] | None
    ) -> None:
        was = previous.get("status") if previous else "UNKNOWN"
        stamp = datetime.fromtimestamp(self.now_fn(), UTC).isoformat(timespec="seconds")
        line = f"{stamp} {component}: {was} -> {status} {detail}".rstrip()
        if self.alert_log is not None:
            self.alert_log.parent.mkdir(parents=True, exist_ok=True)
            with self.alert_log.open("a", encoding="utf-8") as handle:
                handle.write(line + "\n")
        if self.notifier is not None:
            title = f"AI Trading: {component} {status}"
            self.notifier(title, detail or f"{was} -> {status}")

    def snapshot(self, *, stale_after_seconds: float = 1800.0) -> list[dict[str, Any]]:
        """All components with an `age_seconds` and a `stale` flag for the status CLI."""
        now = self.now_fn()
        rows: list[dict[str, Any]] = []
        if not self.directory.exists():
            return rows
        for path in sorted(self.directory.glob("*.json")):
            record = self.read(path.stem)
            if record is None:
                continue
            age = now - float(record.get("updated_at", 0.0))
            record["age_seconds"] = round(age, 1)
            record["stale"] = age > stale_after_seconds
            rows.append(record)
        return rows


def default_monitor(root: Path, *, notify: bool = False) -> HealthMonitor:
    """The monitor every daemon shares. Desktop notifications only for long-lived daemons."""
    return HealthMonitor(
        root / "var" / "health",
        alert_log=root / "var" / "logs" / "alerts.log",
        notifier=macos_notifier if notify else None,
    )


class FailureTracker:
    """Turns a stream of per-call outcomes into a health status.

    One failed Codex call is noise (the decision falls back to REJECT). A run of them
    means the lane is effectively blind and somebody should know.
    """

    def __init__(self, monitor: HealthMonitor, component: str, *, threshold: int = 3) -> None:
        self.monitor = monitor
        self.component = component
        self.threshold = threshold
        self.consecutive = 0

    def success(self) -> None:
        self.consecutive = 0
        self.monitor.update(self.component, "OK", "last call succeeded")

    def failure(self, code: str, detail: str = "") -> None:
        self.consecutive += 1
        if self.consecutive >= self.threshold:
            text = f"{self.consecutive} consecutive failures ({code}): {detail}"
            self.monitor.update(self.component, "DEGRADED", text.replace("\n", " ")[:300])
