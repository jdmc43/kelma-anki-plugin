"""Current-account sync badges and storage size on the main deck list."""

from __future__ import annotations

import html
import os
import re
import time

from anki.media import media_paths_from_col_path
from aqt import mw, gui_hooks

from . import config, consts, features, state, sync_summary
from .kelma_sync_v2 import manifest_cache

_installed = False

# The green "KelmaSync: N cards · X GB" line (see sync_summary.py): computed
# locally from the last sync, in the background, and cached so deck-list
# rendering never performs collection-wide or filesystem work. The TTL picks up
# media that finished downloading after the sync.
_SUMMARY_TTL = 300
_summary_cache: dict[str, tuple] = {}
_summary_running = False
_snapshot_cache: tuple | None = None

# Kelma = green, AnkiWeb = blue.
_COLOR = {consts.KELMA: "#16a34a", consts.ANKIWEB: "#2563eb"}

# Matches a deck-name link in the deck-browser tree, capturing the deck id.
_LINK_RE = re.compile(r"""(<a class="deck[^>]*pycmd\('open:(\d+)'\)">[^<]*</a>)""")
_STYLE = (
    "<style>"
    ".kelma-badges:not(:empty){margin-right:8px;white-space:nowrap;}"
    ".kelma-badge{font-size:11px;border:1px solid;border-radius:4px;"
    "padding:0 4px;margin-right:3px;vertical-align:middle;}"
    ".kelma-badge.synced{opacity:.55;}"
    ".kelma-sizes{padding:4px 10px 2px;font-size:12px;opacity:.9;}"
    "</style>"
)


def _badges(did: int, name: str, pending: dict) -> str:
    services = config.services_for_deck(name)
    spans = []
    for s in config.ui_services():
        if s not in services or not config.has_credentials(s):
            continue
        added, changed = pending[s].get(did, (0, 0))
        cloud = consts.SERVICE_LABEL[s]
        if added or changed:
            text = " ".join(
                p for p in (f"+{added}" if added else "", f"~{changed}" if changed else "") if p
            )
            detail = ", ".join(
                p for p in (f"{added} added" if added else "", f"{changed} changed" if changed else "") if p
            )
            title = f"{cloud}: {detail}"
            cls = "kelma-badge"
        else:
            text = "✓"
            title = f"{cloud}: in sync"
            cls = "kelma-badge synced"
        color = _COLOR[s]
        spans.append(
            f'<span class="{cls}" style="color:{color};border-color:{color}" '
            f'title="{title}">{text}</span>'
        )
    return f'<span class="kelma-badges">{"".join(spans)}</span>'


def _refresh_deck_list() -> None:
    try:
        mw.deckBrowser.refresh()
    except Exception:  # noqa: BLE001
        pass


def _manifest_mtime(col_path: str) -> float:
    try:
        return os.path.getmtime(
            os.path.join(os.path.dirname(col_path), manifest_cache.FILENAME)
        )
    except OSError:
        return 0.0


def _snapshot(col_path: str, endpoint: str, token: str, mtime: float):
    """The last synced server state, reused while the manifest file is unchanged."""
    global _snapshot_cache
    key = (col_path, endpoint, token, mtime)
    if _snapshot_cache and _snapshot_cache[0] == key and time.time() - _snapshot_cache[1] < _SUMMARY_TTL:
        return _snapshot_cache[2]
    manifest = manifest_cache.last_synced(col_path, endpoint, token)
    if manifest is None:
        value = sync_summary.NOT_SYNCED_YET
    else:
        media_dir = media_paths_from_col_path(col_path)[0]
        value = sync_summary.snapshot_from_manifest(
            manifest, lambda name: bool(name) and os.path.isfile(os.path.join(media_dir, name))
        )
    _snapshot_cache = (key, time.time(), value)
    return value


def _summarize(col, snapshot):
    if not isinstance(snapshot, sync_summary.SyncSnapshot):
        return snapshot
    cards = col.db.all("SELECT n.guid, c.ord FROM cards c JOIN notes n ON n.id = c.nid")
    notes = (
        (guid, flds.split("\x1f"), tags.split())
        for guid, flds, tags in col.db.all("SELECT guid, flds, tags FROM notes")
    )
    return sync_summary.summarize(snapshot, cards, notes)


def _summary_state():
    """Cached summary state; recomputed in the background when it is stale."""
    global _summary_running
    col = mw.col
    col_path = str(getattr(col, "path", "") or "")
    cfg = config.get()
    endpoint = str(cfg.get("v2_url") or consts.DEFAULT_V2_URL).rstrip("/")
    token = str(cfg.get("v2_token") or "")
    account = (col_path, endpoint, token)
    key = (account, _manifest_mtime(col_path), col.mod)
    entry = _summary_cache.get("kelma")
    if entry and entry[0] == key and time.time() - entry[1] < _SUMMARY_TTL:
        return entry[2]
    if not _summary_running:
        _summary_running = True

        def work():
            return _summarize(col, _snapshot(col_path, endpoint, token, key[1]))

        def done(future) -> None:
            global _summary_running
            _summary_running = False
            try:
                value = future.result()
            except Exception as err:  # noqa: BLE001
                print(f"Kelma sync summary failed: {err}")
                return
            before = _summary_cache.get("kelma")
            _summary_cache["kelma"] = (key, time.time(), value)
            if before is None or before[2] != value:
                _refresh_deck_list()

        mw.taskman.run_in_background(work, done, uses_collection=True)
    # Keep showing this account's last figure until the new one is ready.
    if entry and entry[0][0] == account:
        return entry[2]
    return sync_summary.LOADING


def invalidate_sizes() -> None:
    """Force the summary to recompute on next render (e.g. after a sync)."""
    global _snapshot_cache
    _summary_cache.clear()
    _snapshot_cache = None


def _sizes_html() -> str:
    if not config.has_credentials(consts.KELMA):
        return ""
    line = html.escape(sync_summary.summary_line(_summary_state()))
    return f'<div class="kelma-sizes"><span style="color:{_COLOR[consts.KELMA]}">{line}</span></div>'


def _on_render(deck_browser, content) -> None:
    try:
        if not features.enabled("deck_badges"):
            return
        # Badges mark Kelma-synced decks; AnkiWeb profiles keep Anki's own
        # sync indicator (native sync never records a Kelma baseline).
        if config.account_provider() != consts.KELMA:
            return
        if not any(config.has_credentials(s) for s in config.ui_services()):
            return
        pending = {s: state.pending_by_did(mw.col, s) for s in config.ui_services()}
        names = {d.id: d.name for d in mw.col.decks.all_names_and_ids()}

        def repl(m: "re.Match") -> str:
            name = names.get(int(m.group(2)))
            if name is None:
                return m.group(1)
            return _badges(int(m.group(2)), name, pending) + m.group(1)

        tree = _LINK_RE.sub(repl, content.tree)
        content.tree = _STYLE + _sizes_html() + tree
    except Exception as err:  # noqa: BLE001 - never break the deck list over a badge
        import traceback
        print(f"Kelma deckbadges _on_render error: {err}\n{traceback.format_exc()}")


def setup() -> None:
    global _installed
    if _installed:
        return
    gui_hooks.deck_browser_will_render_content.append(_on_render)
    _installed = True
    # KelmaDesktop renders the deck browser (moveToState in loadCollection)
    # BEFORE profile_did_open fires, so the first paint happens without our
    # hook. Re-render once so badges + sizes show immediately on startup.
    try:
        if mw.state == "deckBrowser":
            mw.deckBrowser.refresh()
    except Exception:  # noqa: BLE001
        pass
