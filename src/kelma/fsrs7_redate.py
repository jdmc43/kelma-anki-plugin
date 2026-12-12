"""FSRS-7 dates for cards answered in Anki, in the KelmaSync profile.

Anki's scheduler is FSRS-6. When the account uses FSRS-7, every card answered
in the Kelma profile is re-dated right after the answer from its review history
with ``kelma.fsrs7``, the same FSRS-7 KelmaSync runs. The next sync replaces it
with KelmaSync's own date, which matches. Under FSRS-6 nothing here runs and
Anki schedules exactly as before.

A card still in its learning or relearning steps keeps Anki's own step: FSRS-7
follows the same steps (the profile's, which the add-on gives Anki's presets),
so only the graduation date, and FSRS-7's own short delays when there are no
steps, need re-dating.
"""
from __future__ import annotations

from typing import Any, Iterable, Optional

from . import fsrs7
from .kelma_sync_v2 import scheduler_settings, sync_state

# Anki card types and queues.
_TYPE_LRN, _TYPE_REV, _TYPE_RELEARNING = 1, 2, 3
_QUEUE_LRN, _QUEUE_REV = 1, 2
# Anki revlog: "Forget" (reset) entries are Manual (4) with ease 0.
_REVLOG_MANUAL = 4


def scheduler_for(settings: dict[str, Any]) -> fsrs7.Scheduler:
    return fsrs7.Scheduler(fsrs7.Config(
        parameters=tuple(float(value) for value in settings["parameters"]),
        desired_retention=float(settings.get("desired_retention", 0.9) or 0.9),
        learning_steps_seconds=tuple(int(value) for value in settings.get("learning_steps_seconds") or ()),
        relearning_steps_seconds=tuple(int(value) for value in settings.get("relearning_steps_seconds") or ()),
        maximum_interval=int(settings.get("maximum_interval", 36500) or 36500),
        switched_at_ms=int(settings["switched_at_ms"]) if settings.get("switched_at_ms") else None,
        fuzz_since_ms=int(settings["fuzz_since_ms"]) if settings.get("fuzz_since_ms") else None,
    ))


def replay_history(rows: Iterable[tuple[int, int, int]], reset_through: int = 0) -> list[tuple[int, int]]:
    """(review_id, ease) to replay from revlog rows (id, ease, type), oldest first.

    Matches KelmaSync's replay input: answers rated 1-4 after the card's
    schedule reset (the synchronized cutoff, or a later local Forget).
    """
    ordered = sorted(rows)
    cutoff = reset_through
    for review_id, ease, kind in ordered:
        if kind == _REVLOG_MANUAL and ease == 0:
            cutoff = max(cutoff, review_id)
    return [(review_id, ease) for review_id, ease, _ in ordered if review_id > cutoff and 1 <= ease <= 4]


def card_fields(result: fsrs7.Card, reviewed_at_ms: int, today: int, previous_ivl: int) -> dict[str, int]:
    """Anki card fields for an FSRS-7 schedule computed at ``reviewed_at_ms`` (Anki day ``today``)."""
    if result.state == fsrs7.REVIEW:
        days = max(1, round((result.due_at_ms - reviewed_at_ms) / fsrs7.DAY_MS))
        return {"type": _TYPE_REV, "queue": _QUEUE_REV, "due": today + days, "ivl": days, "left": 0}
    card_type = _TYPE_RELEARNING if result.state == fsrs7.RELEARNING else _TYPE_LRN
    return {
        "type": card_type,
        "queue": _QUEUE_LRN,
        "due": result.due_at_ms // 1000,
        "ivl": previous_ivl if card_type == _TYPE_RELEARNING else 0,
        # FSRS-7 picks short-term delays itself: one step is always left today.
        "left": 1001,
    }


def schedule_card(col, card) -> Optional[dict[str, int]]:
    """FSRS-7 fields for ``card`` from its review history; None when FSRS-7 isn't active."""
    settings = scheduler_settings.fsrs7_settings(col)
    if settings is None or getattr(card, "odid", 0):
        return None  # FSRS-6 account, or a filtered deck: leave Anki's schedule
    note = card.note()
    resets = sync_state.load_state(col).get("cardScheduleResets", {})
    reset = resets.get(f"{note.guid}:{card.ord}", {}) if isinstance(resets, dict) else {}
    rows = col.db.all("select id, ease, type from revlog where cid = ?", card.id)
    history = replay_history(((int(i), int(e), int(t)) for i, e, t in rows),
                             int((reset or {}).get("throughReviewId", 0) or 0))
    if not history:
        return None
    result = scheduler_for(settings).replay(history)
    if result is None or result.step is not None:
        return None  # nothing to replay, or still in its steps: Anki's own step stands
    return card_fields(result, history[-1][0], col.sched.today, int(card.ivl or 0))


def redate_answered_card(col, card_id: int) -> bool:
    """Re-date one answered card with FSRS-7; True when it changed."""
    card = col.get_card(card_id)
    fields = schedule_card(col, card)
    if fields is None:
        return False
    if all(getattr(card, name) == value for name, value in fields.items()):
        return False
    for name, value in fields.items():
        setattr(card, name, value)
    # Fold the re-date into the answer's undo step, so one Undo reverts both.
    # (skip_undo_entry would clear Anki's undo queue instead.)
    answer_step = _last_undo_step(col)
    col.update_card(card)
    if answer_step:
        try:
            col.merge_undo_entries(answer_step)
        except Exception as err:  # noqa: BLE001 - then Undo takes two presses
            print(f"Kelma FSRS-7: could not merge undo steps ({err})")
    return True


def _last_undo_step(col) -> int:
    try:
        return int(col.undo_status().last_step or 0)
    except Exception:  # noqa: BLE001 - older Anki or a stand-in collection
        return 0
