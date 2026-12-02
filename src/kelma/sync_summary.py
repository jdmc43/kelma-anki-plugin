"""The green "KelmaSync: N cards · X GB" line above the deck list.

Kelma Review computes the same line from its own collection
(shared/.../KelmaSyncSummary.kt). Both must agree for the same synced state, and
both repos test against the same fixture (kelma_sync_summary_cases.json), so a
change here must also be made there.

Everything is local, from the state of the last completed sync (the cached
server manifest):
- cards: cards in this profile that the server listed at the last sync,
  matched by note GUID and template ordinal;
- waiting: cards in this profile the server did not list (not uploaded yet);
- bytes: media files the server listed and this profile holds, plus the UTF-8
  bytes of the fields and tags of this profile's notes the server listed.
Sizes are binary (1 GB = 1024³ bytes), like the account quota (5 GB free).

No Anki imports: the deck browser hook gathers the inputs.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Iterable

LOADING = "loading"
NOT_SYNCED_YET = "not_synced_yet"

_UNITS = (("KB", 0), ("MB", 1), ("GB", 2))


@dataclass(frozen=True)
class SyncSnapshot:
    """The parts of the last synced server manifest the summary needs."""

    card_keys: frozenset
    note_guids: frozenset
    media_bytes: int  # listed media files this profile holds


@dataclass(frozen=True)
class Summary:
    synced_cards: int
    waiting_cards: int
    synced_bytes: int


def utf8_len(text: str) -> int:
    """UTF-8 length; a lone surrogate counts 3 bytes, as in Kotlin."""
    return len(text.encode("utf-8", "surrogatepass"))


def snapshot_from_manifest(
    manifest: dict[str, Any], media_present: Callable[[str], bool]
) -> SyncSnapshot:
    """Reads the synced card/note identities and held media size from a manifest."""
    card_keys = frozenset(
        (str(card.get("note_guid", "")), int(card.get("ord", 0) or 0))
        for card in manifest.get("cards") or []
    )
    note_guids = frozenset(str(note.get("guid", "")) for note in manifest.get("notes") or [])
    media_bytes = sum(
        int(item.get("size_bytes", 0) or 0)
        for item in manifest.get("media") or []
        if media_present(str(item.get("filename", "")))
    )
    return SyncSnapshot(card_keys, note_guids, media_bytes)


def summarize(
    snapshot: SyncSnapshot,
    local_cards: Iterable[tuple[str, int]],
    local_notes: Iterable[tuple[str, Iterable[str], Iterable[str]]],
) -> Summary:
    """local_cards: (note GUID, ord); local_notes: (GUID, fields, tags)."""
    synced = waiting = 0
    for guid, ord_ in local_cards:
        if (str(guid), int(ord_)) in snapshot.card_keys:
            synced += 1
        else:
            waiting += 1
    note_bytes = sum(
        sum(utf8_len(f) for f in fields) + sum(utf8_len(t) for t in tags)
        for guid, fields, tags in local_notes
        if guid in snapshot.note_guids
    )
    return Summary(synced, waiting, snapshot.media_bytes + note_bytes)


def format_size(size: int) -> str:
    """Whole KB, MB with one decimal, GB with two; half up in integers.

    A value that rounds up to 1024 of a unit is shown in the next unit.
    """
    if size < 1024:
        return f"{max(size, 0)} B"
    index, unit = 0, 1024
    while index < len(_UNITS) - 1 and size >= unit * 1024:
        index += 1
        unit *= 1024
    while True:
        label, decimals = _UNITS[index]
        scale = 10 ** decimals
        scaled = (size * scale * 2 + unit) // (unit * 2)
        if scaled >= 1024 * scale and index < len(_UNITS) - 1:
            index += 1
            unit *= 1024
            continue
        whole, fraction = divmod(scaled, scale)
        number = f"{whole}.{fraction:0{decimals}d}" if decimals else f"{whole}"
        return f"{number} {label}"


def summary_line(state: "Summary | str") -> str:
    """The signed-in line, identical to Kelma Review's for the same state."""
    if state == LOADING:
        return "KelmaSync: …"
    if state == NOT_SYNCED_YET or not isinstance(state, Summary):
        return "KelmaSync: not synced yet"
    cards = "card" if state.synced_cards == 1 else "cards"
    line = f"KelmaSync: {state.synced_cards:,} {cards} · {format_size(state.synced_bytes)}"
    if state.waiting_cards > 0:
        line += f" · {state.waiting_cards:,} waiting to sync"
    return line
