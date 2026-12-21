"""Multi-day research goals for the daily learning agent (trading system, not Cursor).

The learning LaunchAgent keeps 1–3 open goals on a durable board. Each post-market
run may create, advance, validate, apply, or abandon goals. Calendar span per goal
is capped (~15 days). Strategy application still goes through the learning agent's
isolated edit + validate + apply path; this module only tracks the research program.
"""

from __future__ import annotations

import json
import re
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

ACTIVE_STATUSES = frozenset({"active", "validating", "ready_to_apply"})
GOAL_STATUSES = frozenset(
    {"active", "validating", "ready_to_apply", "applied", "abandoned", "expired"}
)
PHASE_NAMES = ("define", "gather", "validate", "apply")
UPDATE_ACTIONS = frozenset(
    {
        "create",
        "note",
        "set_phase",
        "add_finding",
        "ready_to_apply",
        "mark_applied",
        "abandon",
    }
)


class ResearchModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ResearchPhase(ResearchModel):
    name: Literal["define", "gather", "validate", "apply"]
    status: Literal["pending", "active", "done", "skipped"] = "pending"
    notes: str = Field(default="", max_length=800)


class ResearchApplication(ResearchModel):
    applied_on: str | None = None
    files: list[str] = Field(default_factory=list, max_length=30)
    summary: str | None = Field(default=None, max_length=800)


class ResearchDailyLog(ResearchModel):
    day: str
    work: str = Field(max_length=1200)
    next: str = Field(default="", max_length=800)


class ResearchGoal(ResearchModel):
    id: str = Field(max_length=80)
    title: str = Field(max_length=300)
    hypothesis: str = Field(max_length=1200)
    status: Literal["active", "validating", "ready_to_apply", "applied", "abandoned", "expired"] = (
        "active"
    )
    priority: int = Field(default=2, ge=1, le=3)
    opened_on: str
    due_on: str
    methods: list[str] = Field(default_factory=list, max_length=12)
    phases: list[ResearchPhase] = Field(default_factory=list, max_length=8)
    findings: list[str] = Field(default_factory=list, max_length=40)
    application: ResearchApplication = Field(default_factory=ResearchApplication)
    daily_log: list[ResearchDailyLog] = Field(default_factory=list, max_length=40)

    @field_validator("id")
    @classmethod
    def _id_shape(cls, value: str) -> str:
        cleaned = value.strip()
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{1,79}", cleaned):
            raise ValueError("research goal id must be 2-80 safe characters")
        return cleaned


class ResearchBoard(ResearchModel):
    version: int = 1
    updated_at: str | None = None
    goals: list[ResearchGoal] = Field(default_factory=list, max_length=40)


class ResearchUpdate(ResearchModel):
    """One instruction from the daily learning report onto the research board."""

    action: Literal[
        "create",
        "note",
        "set_phase",
        "add_finding",
        "ready_to_apply",
        "mark_applied",
        "abandon",
    ]
    goal_id: str | None = Field(default=None, max_length=80)
    title: str | None = Field(default=None, max_length=300)
    hypothesis: str | None = Field(default=None, max_length=1200)
    priority: int | None = Field(default=None, ge=1, le=3)
    methods: list[str] | None = Field(default=None, max_length=12)
    phase: Literal["define", "gather", "validate", "apply"] | None = None
    notes: str | None = Field(default=None, max_length=1200)
    finding: str | None = Field(default=None, max_length=800)
    next: str | None = Field(default=None, max_length=800)
    files: list[str] | None = Field(default=None, max_length=30)
    application_summary: str | None = Field(default=None, max_length=800)

    @model_validator(mode="after")
    def _action_fields(self) -> ResearchUpdate:
        if self.action == "create":
            if not self.title or not self.hypothesis:
                raise ValueError("create requires title and hypothesis")
        elif self.goal_id is None:
            raise ValueError(f"{self.action} requires goal_id")
        if self.action == "set_phase" and self.phase is None:
            raise ValueError("set_phase requires phase")
        if self.action == "add_finding" and not self.finding:
            raise ValueError("add_finding requires finding")
        if self.action == "note" and not self.notes:
            raise ValueError("note requires notes")
        return self


def default_phases() -> list[ResearchPhase]:
    return [
        ResearchPhase(name="define", status="active", notes="Clarify question and success bar."),
        ResearchPhase(name="gather", status="pending"),
        ResearchPhase(name="validate", status="pending"),
        ResearchPhase(name="apply", status="pending"),
    ]


def empty_board() -> ResearchBoard:
    return ResearchBoard(version=1, updated_at=None, goals=[])


def board_path(root: Path, relative: Path) -> Path:
    return root / relative


def load_research_board(path: Path) -> ResearchBoard:
    if not path.is_file():
        return empty_board()
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return empty_board()
    try:
        return ResearchBoard.model_validate(payload)
    except ValueError:
        return empty_board()


def save_research_board(path: Path, board: ResearchBoard) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    board.updated_at = datetime.now().astimezone().isoformat()
    path.write_text(
        board.model_dump_json(indent=2) + "\n",
        encoding="utf-8",
    )


def active_goals(board: ResearchBoard) -> list[ResearchGoal]:
    return [goal for goal in board.goals if goal.status in ACTIVE_STATUSES]


def expire_overdue_goals(board: ResearchBoard, today: date) -> list[str]:
    """Mark open goals past due_on as expired. Returns expired ids."""
    expired: list[str] = []
    for goal in board.goals:
        if goal.status not in ACTIVE_STATUSES:
            continue
        try:
            due = date.fromisoformat(goal.due_on)
        except ValueError:
            continue
        if due < today:
            goal.status = "expired"
            goal.daily_log.append(
                ResearchDailyLog(
                    day=today.isoformat(),
                    work="Auto-expired: exceeded max research calendar span.",
                    next="",
                )
            )
            expired.append(goal.id)
    return expired


def _slug_title(title: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9]+", "-", title.strip().lower()).strip("-")
    return (slug[:40] or "goal").strip("-")


def _new_goal_id(board: ResearchBoard, today: date, title: str) -> str:
    base = f"rg-{today.isoformat()}-{_slug_title(title)}"
    existing = {goal.id for goal in board.goals}
    if base not in existing:
        return base
    for index in range(2, 50):
        candidate = f"{base}-{index}"
        if candidate not in existing:
            return candidate
    return f"{base}-{datetime.now().strftime('%H%M%S')}"


def _find_goal(board: ResearchBoard, goal_id: str) -> ResearchGoal:
    for goal in board.goals:
        if goal.id == goal_id:
            return goal
    raise KeyError(f"unknown research goal: {goal_id}")


def _set_phase(goal: ResearchGoal, phase: str, notes: str | None) -> None:
    found = False
    for item in goal.phases:
        if item.name == phase:
            item.status = "active"
            if notes:
                item.notes = notes[:800]
            found = True
        elif item.status == "active":
            item.status = "done"
    if not found:
        goal.phases.append(
            ResearchPhase(name=phase, status="active", notes=(notes or "")[:800])  # type: ignore[arg-type]
        )
    if phase == "validate":
        goal.status = "validating"
    elif phase == "apply" and goal.status in ACTIVE_STATUSES:
        goal.status = "ready_to_apply"
    elif goal.status == "expired":
        pass
    elif goal.status not in {"applied", "abandoned"}:
        if phase in {"define", "gather"}:
            goal.status = "active"


def apply_research_updates(
    board: ResearchBoard,
    updates: list[ResearchUpdate],
    *,
    today: date,
    max_active: int = 3,
    max_goal_calendar_days: int = 15,
    applied_files: list[str] | None = None,
) -> dict[str, Any]:
    """Merge report updates into the board with hard caps. Mutates board."""
    expire_overdue_goals(board, today)
    accepted: list[str] = []
    rejected: list[str] = []
    files = list(applied_files or [])

    for update in updates:
        try:
            if update.action == "create":
                if len(active_goals(board)) >= max_active:
                    rejected.append(f"create:{update.title}:MAX_ACTIVE_GOALS")
                    continue
                goal_id = update.goal_id or _new_goal_id(board, today, update.title or "goal")
                if any(goal.id == goal_id for goal in board.goals):
                    rejected.append(f"create:{goal_id}:DUPLICATE_ID")
                    continue
                due = today + timedelta(days=max(1, max_goal_calendar_days))
                board.goals.append(
                    ResearchGoal(
                        id=goal_id,
                        title=update.title or goal_id,
                        hypothesis=update.hypothesis or "",
                        status="active",
                        priority=update.priority or 2,
                        opened_on=today.isoformat(),
                        due_on=due.isoformat(),
                        methods=list(update.methods or []),
                        phases=default_phases(),
                        findings=[],
                        daily_log=[
                            ResearchDailyLog(
                                day=today.isoformat(),
                                work=update.notes or "Opened research goal.",
                                next=update.next or "",
                            )
                        ],
                    )
                )
                accepted.append(f"create:{goal_id}")
                continue

            goal = _find_goal(board, str(update.goal_id))
            if update.action == "note":
                goal.daily_log.append(
                    ResearchDailyLog(
                        day=today.isoformat(),
                        work=str(update.notes),
                        next=update.next or "",
                    )
                )
                if len(goal.daily_log) > 40:
                    goal.daily_log = goal.daily_log[-40:]
                accepted.append(f"note:{goal.id}")
            elif update.action == "set_phase":
                _set_phase(goal, str(update.phase), update.notes)
                goal.daily_log.append(
                    ResearchDailyLog(
                        day=today.isoformat(),
                        work=update.notes or f"Phase -> {update.phase}",
                        next=update.next or "",
                    )
                )
                accepted.append(f"set_phase:{goal.id}:{update.phase}")
            elif update.action == "add_finding":
                goal.findings.append(str(update.finding))
                if len(goal.findings) > 40:
                    goal.findings = goal.findings[-40:]
                goal.daily_log.append(
                    ResearchDailyLog(
                        day=today.isoformat(),
                        work=f"Finding: {update.finding}",
                        next=update.next or "",
                    )
                )
                accepted.append(f"add_finding:{goal.id}")
            elif update.action == "ready_to_apply":
                goal.status = "ready_to_apply"
                _set_phase(goal, "apply", update.notes or "Ready to apply into strategy.")
                accepted.append(f"ready_to_apply:{goal.id}")
            elif update.action == "mark_applied":
                if goal.status != "ready_to_apply":
                    raise ValueError("NOT_READY_TO_APPLY")
                goal.status = "applied"
                for phase in goal.phases:
                    if phase.name == "apply":
                        phase.status = "done"
                        if update.notes:
                            phase.notes = update.notes[:800]
                    elif phase.status == "active":
                        phase.status = "done"
                goal.application = ResearchApplication(
                    applied_on=today.isoformat(),
                    files=list(update.files or files)[:30],
                    summary=update.application_summary or update.notes,
                )
                goal.daily_log.append(
                    ResearchDailyLog(
                        day=today.isoformat(),
                        work=update.notes or "Applied research into the running strategy.",
                        next="",
                    )
                )
                accepted.append(f"mark_applied:{goal.id}")
            elif update.action == "abandon":
                goal.status = "abandoned"
                goal.daily_log.append(
                    ResearchDailyLog(
                        day=today.isoformat(),
                        work=update.notes or "Abandoned.",
                        next="",
                    )
                )
                accepted.append(f"abandon:{goal.id}")
            else:
                rejected.append(f"{update.action}:UNSUPPORTED")
        except (KeyError, ValueError) as exc:
            rejected.append(f"{update.action}:{update.goal_id}:{exc}")

    # Hard cap: if creates somehow exceeded, expire lowest-priority newest extras.
    while len(active_goals(board)) > max_active:
        extras = sorted(
            active_goals(board),
            key=lambda goal: (-goal.priority, goal.opened_on, goal.id),
            reverse=True,
        )
        victim = extras[0]
        victim.status = "abandoned"
        victim.daily_log.append(
            ResearchDailyLog(
                day=today.isoformat(),
                work="Auto-abandoned: exceeded max concurrent research goals.",
                next="",
            )
        )
        rejected.append(f"cap:{victim.id}:MAX_ACTIVE_GOALS")

    return {
        "accepted": accepted,
        "rejected": rejected,
        "active_count": len(active_goals(board)),
        "active_ids": [goal.id for goal in active_goals(board)],
    }


def board_for_evidence(board: ResearchBoard, *, today: date) -> dict[str, Any]:
    """Compact board view for the learning prompt."""
    expire_overdue_goals(board, today)
    active = active_goals(board)
    recent_closed = [
        goal for goal in board.goals if goal.status in {"applied", "abandoned", "expired"}
    ][-8:]
    return {
        "rules": {
            "max_active_goals": "1-3 concurrent",
            "max_goal_calendar_days": 15,
            "owner": "daily learning agent inside the trading system",
            "application": (
                "Useful validated research may be implemented in the isolated workspace "
                "and auto-merged when tests pass; mark_applied after a successful merge."
            ),
        },
        "active_count": len(active),
        "active_goals": [goal.model_dump(mode="json") for goal in active],
        "recent_closed_goals": [goal.model_dump(mode="json") for goal in recent_closed],
    }
