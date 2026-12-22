"""Card prerequisites in Anki: hold back the cards that wait.

KelmaSync keeps card links (card_links_v1): "card A must be answered correctly
before card B". Kelma Review, kelma.tech and Immersion leave a waiting card out
of the queue (frontier.py). Anki's queue can't be changed by an add-on, so the
cards that wait are buried with Anki's own scheduler bury, the state Anki's
sibling burying uses: Anki unburies them itself at the next day, so nothing is
left behind if the add-on is removed. Only the cards this add-on buried are
ever unburied again (they're recorded per day); a sibling bury or one the user
made is never touched. Suspending (synced user intent) or tags (note edits)
would change the learner's data, so neither is used.

The links come with the server manifest (their own cursor: card_links_since)
and are kept in kelma_prerequisites.json next to the collection, with the
buries of the day. Linking happens in Kelma Review; Anki only follows.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Iterable

from . import frontier
from .portable_files import replace_with_retry

STATE_FILE = "kelma_prerequisites.json"
_CHUNK = 500


def links_from_manifest(manifest: dict[str, Any]) -> list[list[Any]] | None:
    """The links in force from a manifest's link rows, or None when the
    manifest has none (an older server, or links weren't asked for)."""
    rows = manifest.get("card_links")
    if not isinstance(rows, list):
        return None
    links = []
    for row in rows:
        if not isinstance(row, dict) or row.get("linked") is not True:
            continue
        try:
            link = [str(row["prerequisite_note_guid"]), int(row["prerequisite_ord"]),
                    str(row["dependent_note_guid"]), int(row["dependent_ord"])]
            # A fifth item: the link counts only until the dependent is learned (card_links_v2).
            links.append([*link, True] if row.get("until_learned") is True else link)
        except (KeyError, TypeError, ValueError):
            continue
    return sorted(links)


def _path(col) -> Path:
    return Path(os.path.dirname(col.path)) / STATE_FILE


def load_state(col) -> dict[str, Any]:
    try:
        state = json.loads(_path(col).read_text("utf-8"))
    except (OSError, ValueError):
        state = {}
    if not isinstance(state, dict):
        state = {}
    if not isinstance(state.get("links"), list):
        state["links"] = []
    buried = state.get("buried")
    if not isinstance(buried, dict) or not isinstance(buried.get("card_ids"), list):
        state["buried"] = {"day": None, "card_ids": []}
    return state


def _save_state(col, state: dict[str, Any]) -> None:
    path = _path(col)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(state, indent=2), "utf-8")
    replace_with_retry(temporary, path)


def save_links(col, links: list[list[Any]]) -> None:
    state = load_state(col)
    state["links"] = links
    _save_state(col, state)


def _chunks(values: list, size: int = _CHUNK) -> Iterable[list]:
    for start in range(0, len(values), size):
        yield values[start:start + size]


def waiting_card_ids(col, links: list[list[Any]]) -> set[int]:
    """The Anki cards that wait for their prerequisites."""
    pairs = [((p_guid, p_ord), (d_guid, d_ord), kind == [True]) for p_guid, p_ord, d_guid, d_ord, *kind in links]
    if not pairs:
        return set()
    guids = sorted({key[0] for pair in pairs for key in pair[:2]})
    rows = []
    for chunk in _chunks(guids):
        marks = ",".join("?" * len(chunk))
        rows += col.db.all(
            f"SELECT c.id, n.guid, c.ord, c.type, c.queue, c.did, c.odid FROM cards c "
            f"JOIN notes n ON n.id = c.nid WHERE n.guid IN ({marks})", *chunk,
        )
    endpoints = {key for pair in pairs for key in pair[:2]}
    rows = [row for row in rows if (str(row[1]), int(row[2])) in endpoints]
    last_ease: dict[int, int] = {}
    for chunk in _chunks([int(row[0]) for row in rows]):
        marks = ",".join("?" * len(chunk))
        for cid, ease in col.db.all(
            f"SELECT cid, ease FROM revlog WHERE id IN (SELECT max(id) FROM revlog "
            f"WHERE cid IN ({marks}) AND ease BETWEEN 1 AND 4 GROUP BY cid)", *chunk,
        ):
            last_ease[int(cid)] = int(ease)
    switches: dict[int, bool] = {}

    def deck_on(did: int) -> bool:
        if did not in switches:
            deck = col.decks.get(did, default=False)
            switches[did] = not (deck and deck.get("prerequisites") is False)
        return switches[did]

    cards: dict[frontier.Key, frontier.FrontierCard] = {}
    card_ids: dict[frontier.Key, int] = {}
    for cid, guid, ord_, typ, queue, did, odid in rows:
        key = (str(guid), int(ord_))
        ease = last_ease.get(int(cid))
        # A new card (never answered, or forgotten since) has no latest answer.
        answer = frontier.NONE if int(typ) == 0 or ease is None else (
            frontier.AGAIN if ease == 1 else frontier.PASS)
        cards[key] = frontier.FrontierCard(answer, int(queue) == -1, deck_on(int(odid or did)))
        card_ids[key] = int(cid)
    return {card_ids[key] for key in frontier.waiting(pairs, cards)}


def apply(col, *, merge_into_undo_step: int | None = None) -> bool:
    """Bury the cards that wait and unbury the ones this add-on buried that no
    longer wait. Returns whether anything changed. With merge_into_undo_step
    (after an answer), the change joins that undo step, so Anki's Undo still
    undoes the answer, and the hold-back with it."""
    state = load_state(col)
    waiting = waiting_card_ids(col, state["links"]) if state["links"] else set()
    today = int(col.sched.today)
    # What this add-on buried, on any day: Anki unburies at the start of a new
    # day by itself, but maybe not yet; a card still buried is still ours.
    ours = set(map(int, state["buried"]["card_ids"]))
    known = sorted(waiting | ours)
    queues: dict[int, int] = {}
    for chunk in _chunks(known):
        marks = ",".join("?" * len(chunk))
        queues.update({int(cid): int(queue) for cid, queue in col.db.all(
            f"SELECT id, queue FROM cards WHERE id IN ({marks})", *chunk)})
    to_bury = sorted(cid for cid in waiting if queues.get(cid, -1) >= 0)
    to_unbury = sorted(cid for cid in ours - waiting if queues.get(cid) == -2)
    if to_bury:
        col.sched.bury_cards(to_bury, manual=False)
    if to_unbury:
        col.sched.unbury_cards(to_unbury)
    if merge_into_undo_step and (to_bury or to_unbury):
        try:
            col.merge_undo_entries(merge_into_undo_step)
        except Exception as err:  # noqa: BLE001 - undo grouping is a convenience
            print(f"Kelma prerequisites: could not merge undo steps ({err})")
    still_ours = {cid for cid in ours & waiting if queues.get(cid) == -2}
    state["buried"] = {"day": today, "card_ids": sorted(still_ours | set(to_bury))}
    _save_state(col, state)
    return bool(to_bury or to_unbury)
