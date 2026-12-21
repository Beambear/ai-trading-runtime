from __future__ import annotations

from datetime import date, timedelta

import pytest

from trading.research import (
    ResearchUpdate,
    active_goals,
    apply_research_updates,
    board_for_evidence,
    empty_board,
    expire_overdue_goals,
    load_research_board,
    save_research_board,
)


def test_create_note_phase_and_apply_flow(tmp_path) -> None:
    board = empty_board()
    today = date(2026, 12, 12)
    merge = apply_research_updates(
        board,
        [
            ResearchUpdate(
                action="create",
                title="Short holds leave money on table",
                hypothesis="Extending winners past 90m improves live PnL.",
                methods=["live_observation", "hold_extension_outcomes", "replay"],
                notes="Opened from this week's short-hold pattern.",
                priority=1,
            )
        ],
        today=today,
        max_active=3,
        max_goal_calendar_days=15,
    )
    assert merge["active_count"] == 1
    goal = active_goals(board)[0]
    assert goal.due_on == (today + timedelta(days=15)).isoformat()
    goal_id = goal.id

    apply_research_updates(
        board,
        [
            ResearchUpdate(
                action="set_phase",
                goal_id=goal_id,
                phase="gather",
                notes="Collect extend vs non-extend outcomes.",
            ),
            ResearchUpdate(
                action="add_finding",
                goal_id=goal_id,
                finding="Only 1/6 extend reviews granted time this week.",
            ),
            ResearchUpdate(
                action="ready_to_apply",
                goal_id=goal_id,
                notes="Enough multi-day signal to try a prompt nudge.",
            ),
            ResearchUpdate(
                action="mark_applied",
                goal_id=goal_id,
                files=["src/trading/codex_adapter.py"],
                application_summary="Prompt prefers longer holds when volume confirms.",
            ),
        ],
        today=today,
        applied_files=["src/trading/codex_adapter.py"],
    )
    assert active_goals(board) == []
    closed = next(item for item in board.goals if item.id == goal_id)
    assert closed.status == "applied"
    assert closed.application.files == ["src/trading/codex_adapter.py"]

    path = tmp_path / "board.json"
    save_research_board(path, board)
    reloaded = load_research_board(path)
    assert reloaded.goals[0].status == "applied"


def test_max_three_active_and_auto_expire() -> None:
    board = empty_board()
    today = date(2026, 12, 12)
    for index in range(3):
        apply_research_updates(
            board,
            [
                ResearchUpdate(
                    action="create",
                    title=f"Goal {index}",
                    hypothesis=f"Hypothesis {index}",
                )
            ],
            today=today,
        )
    fourth = apply_research_updates(
        board,
        [
            ResearchUpdate(
                action="create",
                title="Goal overflow",
                hypothesis="Should be rejected",
            )
        ],
        today=today,
    )
    assert fourth["active_count"] == 3
    assert any("MAX_ACTIVE_GOALS" in item for item in fourth["rejected"])

    victim = active_goals(board)[0]
    victim.due_on = (today - timedelta(days=1)).isoformat()
    expired = expire_overdue_goals(board, today)
    assert victim.id in expired
    assert victim.status == "expired"
    evidence = board_for_evidence(board, today=today)
    assert evidence["active_count"] == 2


def test_update_validation() -> None:
    with pytest.raises(ValueError):
        ResearchUpdate(action="create", title="Only title")
    with pytest.raises(ValueError):
        ResearchUpdate(action="note", goal_id="rg-1")
