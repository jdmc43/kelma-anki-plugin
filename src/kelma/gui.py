"""Kelma menu, profile account dialogs, and the Sync button integration.

Each Anki profile syncs with exactly one provider. A KelmaSync profile runs a
two-way local ↔ KelmaSync sync of its own collection; AnkiWeb profiles keep
Anki's native sync. Nothing here copies, compares, or publishes between the two.
"""

from __future__ import annotations

import difflib
import json
import re
import sys
from concurrent.futures import Future
from pathlib import Path

from aqt import gui_hooks, mw
from aqt.qt import (
    QAbstractItemView,
    QAction,
    QApplication,
    QCheckBox,
    QComboBox,
    QCursor,
    QDialog,
    QDialogButtonBox,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QKeySequence,
    QLineEdit,
    QMenu,
    QPushButton,
    QRadioButton,
    pyqtSignal,
    QTableWidget,
    QTableWidgetItem,
    QPlainTextEdit,
    QTextBrowser,
    QTimer,
    Qt,
    QVBoxLayout,
    QWidget,
    QWidgetAction,
)
from aqt.utils import tooltip, askUser

from . import accounts, branding, config, consts, deckbadges, features, legacy_copies, paths, progress_log, state, sync_server, updater
from .kelma_sync_v2 import kelma_queue, prerequisites

_orig_sync = None
_V2_ACTIVE_ACTION: str | None = None


def _v2_active_message() -> str | None:
    if _V2_ACTIVE_ACTION == "sync":
        return "A KelmaSync sync is already running. Please wait for its completion toast, then compare."
    if _V2_ACTIVE_ACTION == "compare":
        return "A KelmaSync compare is already running. Please wait for it to finish."
    if _V2_ACTIVE_ACTION == "reset":
        return "Local data is being reset for a fresh KelmaSync restore."
    if _V2_ACTIVE_ACTION == "media-reset":
        return "Local KelmaSync media is being deleted and redownloaded."
    if _V2_ACTIVE_ACTION == "merge":
        return "Account collections are being merged. Wait for completion."
    return None


def _fmt_gb(nbytes: int) -> str:
    return f"{nbytes / (1024 ** 3):.2f} GB"


def _esc(text: str) -> str:
    """HTML-escape note field content for safe display in QTextBrowser."""
    return (
        text.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace("\n", "<br>")
    )


def _strip_html(text: str) -> str:
    """Strip HTML tags from an Anki note field, leaving plain text.

    Anki fields are HTML (e.g. ``<div dir="rtl">مرحبا</div>``). Escaping that
    buries the text under literal ``&lt;div&gt;`` — so we strip tags first and
    diff/display the plain text. Whitespace is collapsed; ``<br>``/``<p>``
    become newlines before stripping so line breaks survive.
    """
    import re
    # Convert block-level tags to newlines before stripping.
    text = re.sub(r"<(?:br|/p|/div)\s*>", "\n", text, flags=re.IGNORECASE)
    # Remove all remaining tags.
    text = re.sub(r"<[^>]+>", "", text)
    # Decode common HTML entities.
    text = (
        text.replace("&nbsp;", " ")
        .replace("&amp;", "&")
        .replace("&lt;", "<")
        .replace("&gt;", ">")
        .replace("&quot;", '"')
        .replace("&#39;", "'")
    )
    # Collapse runs of spaces (but preserve newlines).
    lines = [" ".join(line.split()) for line in text.split("\n")]
    return "\n".join(lines).strip()


def _render_field_diff(local: str, server: str) -> tuple[str, str]:
    """Render two field values as HTML with inline character-level diff.

    HTML is stripped to plain text first (Anki fields are HTML), so the diff is
    on actual content, not markup. Uses ``difflib.SequenceMatcher`` to highlight
    exact spans that differ. Returns ``(local_html, server_html)``.
    """
    local = _strip_html(local)
    server = _strip_html(server)
    if local == server:
        return _esc(local), _esc(server)

    sm = difflib.SequenceMatcher(None, local, server)
    local_parts: list[str] = []
    server_parts: list[str] = []
    for tag, l1, l2, s1, s2 in sm.get_opcodes():
        l_chunk = local[l1:l2]
        s_chunk = server[s1:s2]
        if tag == "equal":
            local_parts.append(_esc(l_chunk))
            server_parts.append(_esc(s_chunk))
        else:
            # Differing spans: highlight with a bright inline mark so the
            # exact change is visible even within a long field.
            if l_chunk:
                local_parts.append(
                    f"<mark style='background:#8b3a3a; color:#fff; "
                    f"border-radius:2px;'>{_esc(l_chunk)}</mark>"
                )
            if s_chunk:
                server_parts.append(
                    f"<mark style='background:#3a6b8b; color:#fff; "
                    f"border-radius:2px;'>{_esc(s_chunk)}</mark>"
                )
    local_html = "".join(local_parts) or "<i style='color:#555'>(empty)</i>"
    server_html = "".join(server_parts) or "<i style='color:#555'>(empty)</i>"
    return local_html, server_html


# -----------------------------------------------------------------------------
# Profile-backed account separation
# -----------------------------------------------------------------------------
_ACCOUNT_LABELS = {
    accounts.ANKIWEB: "AnkiWeb",
    accounts.KELMA: "KelmaSync",
}


def _current_account_provider() -> str | None:
    return config.account_provider()


def _current_account_label() -> str:
    provider = _current_account_provider()
    return _ACCOUNT_LABELS.get(provider, "Not configured")


class AccountDialog(QDialog):
    """Assign one cloud provider to each Anki profile/collection."""

    def __init__(self, parent=None) -> None:
        super().__init__(parent or mw)
        self.setWindowTitle("Cloud accounts")
        self.resize(620, 360)
        layout = QVBoxLayout(self)
        layout.addWidget(_brand_header("Separate cloud accounts"))
        help_text = QLabel(
            "Each Anki profile is one account with its own collection, synced "
            "with either AnkiWeb or KelmaSync. Normal sync only contacts that "
            "account; decks move between accounts only through explicit Transfer operations."
        )
        help_text.setWordWrap(True)
        layout.addWidget(help_text)

        profiles = list(mw.pm.profiles())
        records = accounts.load_registry(mw.pm.base)
        self.table = QTableWidget(len(profiles), 4)
        self.table.setHorizontalHeaderLabels(["Account / Anki profile", "Cloud", "KelmaSync server", "Collection"])
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        self._profiles = profiles
        self._selectors: dict[str, QComboBox] = {}
        for row, profile in enumerate(profiles):
            label = profile + (" (current)" if profile == mw.pm.name else "")
            item = QTableWidgetItem(label)
            item.setData(Qt.ItemDataRole.UserRole, profile)
            self.table.setItem(row, 0, item)
            selector = QComboBox()
            selector.addItem("AnkiWeb", accounts.ANKIWEB)
            selector.addItem("KelmaSync", accounts.KELMA)
            selected = selector.findData(accounts.effective_provider(records, profile))
            selector.setCurrentIndex(max(0, selected))
            self.table.setCellWidget(row, 1, selector)
            self._selectors[profile] = selector
            server_url = config.server_url_for_profile(profile)
            server_item = QTableWidgetItem(
                sync_server.label(server_url)
                if accounts.effective_provider(records, profile) == accounts.KELMA
                else "—"
            )
            server_item.setToolTip(server_url)
            self.table.setItem(row, 2, server_item)
            path = accounts.collection_path(mw.pm.base, profile)
            self.table.setItem(row, 3, QTableWidgetItem("Available" if path.exists() else "Not created"))
        if mw.pm.name in profiles:
            self.table.selectRow(profiles.index(mw.pm.name))
        layout.addWidget(self.table)

        actions = QHBoxLayout()
        save = QPushButton("Save")
        save.clicked.connect(self._save)
        switch = QPushButton("Switch to selected")
        switch.clicked.connect(self._switch)
        merge = QPushButton("Transfer or merge decks…")
        merge.clicked.connect(self._merge)
        server = QPushButton("Sync server…")
        server.setToolTip("Choose the KelmaSync server for the current profile")
        server.clicked.connect(self._server)
        profiles_button = QPushButton("Add or remove profiles…")
        profiles_button.clicked.connect(self._profiles_manager)
        actions.addWidget(save)
        actions.addWidget(switch)
        actions.addWidget(merge)
        actions.addWidget(server)
        actions.addWidget(profiles_button)
        layout.addLayout(actions)

        close = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        close.rejected.connect(self.reject)
        layout.addWidget(close)

    def _selected_profile(self) -> str | None:
        row = self.table.currentRow()
        if row < 0:
            return None
        item = self.table.item(row, 0)
        return str(item.data(Qt.ItemDataRole.UserRole)) if item else None

    def _save(self) -> None:
        records = {
            profile: selector.currentData()
            for profile, selector in self._selectors.items()
            if selector.currentData() in accounts.PROVIDERS
        }
        accounts.save_registry(mw.pm.base, records)
        tooltip("Cloud account assignments saved.", parent=self)

    def _switch(self) -> None:
        if _V2_ACTIVE_ACTION:
            tooltip(_v2_active_message() or "Wait for synchronization to finish.", parent=self)
            return
        profile = self._selected_profile()
        if not profile:
            return
        self._save()
        if profile == mw.pm.name:
            tooltip("That account is already open.", parent=self)
            return
        self.accept()
        _switch_to_profile(profile)

    def _merge(self) -> None:
        if _V2_ACTIVE_ACTION:
            tooltip(_v2_active_message() or "Wait for synchronization to finish.", parent=self)
            return
        profile = self._selected_profile()
        if not profile or profile == mw.pm.name:
            tooltip("Select a different configured account to merge.", parent=self)
            return
        self._save()
        self.accept()
        _merge_profile_into_current(profile)

    def _server(self) -> None:
        self._save()
        self.accept()
        _open_sync_server_dialog()

    def _profiles_manager(self) -> None:
        if _V2_ACTIVE_ACTION:
            tooltip(_v2_active_message() or "Wait for synchronization to finish.", parent=self)
            return
        self._save()
        self.accept()
        mw.unloadProfileAndShowProfileManager()


def _merge_profile_into_current(source_profile: str | None = None) -> None:
    global _V2_ACTIVE_ACTION
    if _V2_ACTIVE_ACTION:
        tooltip(_v2_active_message() or "Wait for synchronization to finish.")
        return
    candidates = [
        account.profile
        for account in accounts.accounts(mw.pm.base, list(mw.pm.profiles()))
        if account.profile != mw.pm.name
        and accounts.collection_path(mw.pm.base, account.profile).exists()
    ]
    if not candidates:
        tooltip("Open another account once (for example Kelma) before transferring decks.")
        return
    if source_profile is not None and source_profile not in candidates:
        tooltip("The selected account collection is unavailable.")
        return

    from .account_transfer import AccountTransferDialog

    _V2_ACTIVE_ACTION = "merge"
    try:
        AccountTransferDialog(mw, preselected_profile=source_profile).exec()
    finally:
        _V2_ACTIVE_ACTION = None


# -----------------------------------------------------------------------------
# Sync button integration
# -----------------------------------------------------------------------------
def _brand_header(text: str) -> QWidget:
    """A menu/dialog header row: the Kelma star logo (if enabled) + a title,
    tinted with the Kelma accent when the theme toggle is on."""
    w = QWidget()
    row = QHBoxLayout(w)
    row.setContentsMargins(14, 0, 14, 6)
    row.setSpacing(8)
    if branding.logo_enabled():
        icon = QLabel()
        icon.setPixmap(branding.star_pixmap(18))
        row.addWidget(icon)
    if branding.theme_enabled():
        title = QLabel(f'<b style="color:{branding.accent()};">{text}</b>')
    else:
        title = QLabel(f"<b>{text}</b>")
    row.addWidget(title)
    row.addStretch(1)
    return w


def _wrapped_sync() -> None:
    cfg = config.get()
    if config.kelmasync_only():
        _v2_sync_menu()
        return
    if not cfg["enabled"] or not cfg["wrap_sync_button"]:
        if _orig_sync:
            return _orig_sync()
        return
    _v2_sync_menu()


def _install_sync_hook() -> None:
    global _orig_sync
    if _orig_sync is not None:
        return
    _orig_sync = mw.on_sync_button_clicked
    mw.on_sync_button_clicked = _wrapped_sync
    mw.onSync = _wrapped_sync  # legacy alias used by some callers


_orig_collection_sync = None


def _install_native_sync_guard() -> None:
    """Never run Anki's native sync for KelmaSync profiles.

    `_sync_collection_and_media` is the single chokepoint for Anki's native sync —
    auto-sync on open/close, the Y shortcut, and the (unwrapped) Sync button all
    route through it. For KelmaSync profiles we make it a no-op (still calling
    the continuation so open/close proceeds), so a Kelma collection never reaches
    whichever AnkiWeb login happens to be present.
    """
    global _orig_collection_sync
    if _orig_collection_sync is not None:
        return
    _orig_collection_sync = mw._sync_collection_and_media

    def guarded(after_sync):
        cfg = config.get()
        provider = _current_account_provider()
        if config.kelmasync_only() or (
            cfg.get("enabled", True)
            and cfg.get("block_native_sync", True)
            and provider != accounts.ANKIWEB
        ):
            # Kelma collections must never auto-sync into whichever AnkiWeb
            # login happens to be present.
            after_sync()
        else:
            _orig_collection_sync(after_sync)

    mw._sync_collection_and_media = guarded


# -----------------------------------------------------------------------------
# KelmaSync v2
# -----------------------------------------------------------------------------
def _ensure_v2_vendor() -> None:
    """Expose the vendored .kelma_sync_v2 package as top-level kelma_sync_v2.

    We intentionally do NOT add the addon directory to sys.path, because add-on
    module names could shadow Python stdlib modules.
    """
    if "kelma_sync_v2" in sys.modules:
        return
    from . import kelma_sync_v2 as vendored
    sys.modules["kelma_sync_v2"] = vendored


class V2LoginDialog(QDialog):
    """Simple KelmaSync sign-in dialog with inline error feedback."""

    def __init__(self, parent, client, cfg: dict, endpoint: str) -> None:
        super().__init__(parent)
        self._client = client
        self.auth_out = None
        self.username_value = ""
        self._signing_in = False
        self.client_label = "KelmaDesktop" if config.kelmasync_only() else "Anki plugin"

        self.change_server = False
        kelma_server = sync_server.is_default(endpoint)
        server_name = sync_server.label(endpoint)
        if kelma_server:
            self.setWindowTitle(
                "Sign in to KelmaDesktop" if config.kelmasync_only() else "Sign in to KelmaSync"
            )
        else:
            self.setWindowTitle(f"Sign in to {server_name}")
        self.setModal(True)
        self.setMinimumWidth(420)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 20, 20, 16)
        layout.setSpacing(8)

        title = QLabel(
            "Sign in to your Kelma account" if kelma_server else f"Sign in to {_esc(server_name)}"
        )
        font = title.font()
        font.setPointSize(15)
        font.setBold(True)
        title.setFont(font)
        layout.addWidget(title)

        if kelma_server:
            account_text = (
                'Use the same email and password as your '
                '<a href="https://kelma.tech">Kelma Immersion account</a>.'
            )
        else:
            account_text = (
                "Use your account on this KelmaSync server. Accounts on it are "
                "created by whoever runs the server."
            )
        if not config.kelmasync_only():
            account_text += " This is separate from your AnkiWeb login."
        account_help = QLabel(account_text)
        account_help.setOpenExternalLinks(True)
        account_help.setWordWrap(True)
        layout.addWidget(account_help)

        profile_name = _esc(str(getattr(mw.pm, "name", "") or ""))
        server_line = QLabel(
            f"<span style='color:#888'>Server for profile “{profile_name}”:</span> "
            f"<b>{_esc(server_name if kelma_server else endpoint)}</b>"
            + " &nbsp;<a href='change'>Change…</a>"
        )
        server_line.setWordWrap(True)
        server_line.setToolTip(endpoint)
        server_line.linkActivated.connect(self._change_server)
        layout.addWidget(server_line)
        if sync_server.is_unencrypted(endpoint) and not sync_server.is_local(endpoint):
            warning = QLabel("⚠ This server address is not encrypted (http://). Your password is sent in the clear.")
            warning.setStyleSheet("color: #b45309;")
            warning.setWordWrap(True)
            layout.addWidget(warning)
        layout.addSpacing(6)

        layout.addWidget(QLabel("Email" if kelma_server else "Email or username"))
        self.email = QLineEdit(str(cfg.get("v2_username", "")))
        self.email.setPlaceholderText("you@example.com")
        layout.addWidget(self.email)

        layout.addWidget(QLabel("Password"))
        self.password = QLineEdit()
        self.password.setEchoMode(QLineEdit.EchoMode.Password)
        layout.addWidget(self.password)

        self.show_password = QCheckBox("Show password")
        self.show_password.toggled.connect(
            lambda shown: self.password.setEchoMode(
                QLineEdit.EchoMode.Normal if shown else QLineEdit.EchoMode.Password
            )
        )
        layout.addWidget(self.show_password)

        self.error = QLabel("")
        self.error.setStyleSheet("color: #b91c1c;")
        self.error.setWordWrap(True)
        self.error.hide()
        layout.addWidget(self.error)

        if kelma_server:
            links = QLabel(
                '<a href="https://kelma.tech/signup">Create a free Kelma account</a>'
                ' &nbsp;·&nbsp; <a href="https://kelma.tech/signin">Forgot password?</a>'
            )
            links.setOpenExternalLinks(True)
            layout.addWidget(links)

        layout.addSpacing(4)
        buttons = QDialogButtonBox()
        self.sign_in = buttons.addButton(
            "Sign In to Kelma" if kelma_server else "Sign In", QDialogButtonBox.ButtonRole.AcceptRole
        )
        self.sign_in.setDefault(True)
        cancel = buttons.addButton(QDialogButtonBox.StandardButton.Cancel)
        self.sign_in.clicked.connect(self._sign_in)
        cancel.clicked.connect(self.reject)
        layout.addWidget(buttons)

        (self.password if self.email.text().strip() else self.email).setFocus()

    def _change_server(self, _link: str = "") -> None:
        self.change_server = True
        self.reject()

    def _show_error(self, message: str) -> None:
        clean = re.sub(r"^.*?:\s*", "", str(message)).strip()
        self.error.setText(
            clean
            or "Sign-in failed. Use the email and password for your Kelma Immersion account."
        )
        self.error.show()
        self.password.selectAll()
        self.password.setFocus()

    def _sign_in(self) -> None:
        username = self.email.text().strip()
        password = self.password.text()
        if not username or not password:
            self._show_error("Enter both your email and password.")
            return
        if self._signing_in:
            return
        self.error.hide()
        self.sign_in.setEnabled(False)
        self._signing_in = True
        client, label = self._client, self.client_label

        # The login request can take up to the client timeout; run it off the
        # UI thread instead of blocking it (or pumping events re-entrantly).
        def done(future: Future) -> None:
            self._signing_in = False
            try:
                if not self.isVisible():
                    return  # cancelled while the request was in flight
                self.sign_in.setEnabled(True)
            except RuntimeError:
                return  # dialog already destroyed
            try:
                auth = future.result()
            except Exception as err:  # noqa: BLE001
                self._show_error(str(err))
                return
            self.auth_out = auth
            self.username_value = username
            self.accept()

        mw.taskman.run_in_background(
            lambda: client.login(username, password, label), done, uses_collection=False
        )


def _v2_client_or_login():
    """Return a V2Client, showing one polished sign-in dialog if needed."""
    try:
        _ensure_v2_vendor()
        from kelma_sync_v2.client import V2Client
    except Exception as err:  # noqa: BLE001
        tooltip(f"KelmaSync client package is not installed: {err}")
        return None

    while True:
        cfg = config.get()
        endpoint = cfg.get("v2_url") or consts.DEFAULT_V2_URL
        token = cfg.get("v2_token") or ""
        # Login delegates to Kelma Immersion and may include a live account-status
        # check, so do not use the old 12-second UI timeout.
        client = V2Client(endpoint, token=token, timeout=30)
        if token:
            return client

        dialog = V2LoginDialog(mw, client, cfg, endpoint)
        if dialog.exec() == QDialog.DialogCode.Accepted and dialog.auth_out is not None:
            break
        if not dialog.change_server or not SyncServerDialog(mw).exec():
            return None
        # The profile now points at another server: sign in there.

    cfg["v2_url"] = endpoint
    cfg["v2_username"] = dialog.username_value
    cfg["v2_token"] = dialog.auth_out.token
    cfg["v2_client_id"] = dialog.auth_out.client_id
    cfg["v2_client_label"] = dialog.client_label
    config.save(cfg)
    tooltip(f"Signed in to {sync_server.label(endpoint)}.")
    return client


class V2FullDiffDialog(QDialog):
    """Compare this profile's collection with KelmaSync and resolve differences."""

    _progress_signal = pyqtSignal(str)

    def __init__(self, parent=None, *, reconcile_mode: bool = False) -> None:
        super().__init__(parent)
        self._reconcile_mode = reconcile_mode
        self.setWindowTitle(
            "Resolve local / KelmaSync differences" if reconcile_mode else "KelmaSync compare"
        )
        self.resize(1000, 640)
        self._client = None

        layout = QVBoxLayout(self)
        if reconcile_mode:
            intro_text = (
                "An ambiguous concurrent difference needs your choice. "
                "Keep the local collection or the KelmaSync version."
            )
            intro = QLabel(intro_text)
            intro.setWordWrap(True)
            layout.addWidget(intro)
        top_row = QHBoxLayout()
        top_row.addWidget(QLabel("Resource:"))
        self.resource_combo = QComboBox()
        self.resource_combo.addItems(["Notes", "Notetypes", "Decks", "Cards"])
        self.resource_combo.currentIndexChanged.connect(self._populate)
        top_row.addWidget(self.resource_combo)
        top_row.addStretch()

        self.btn_accept_all = QPushButton("Use KelmaSync for all")
        self.btn_accept_all.clicked.connect(self._accept_all)
        top_row.addWidget(self.btn_accept_all)
        local_source = "Local collection"
        self.btn_force_all = QPushButton(f"Use {local_source} for all")
        self.btn_force_all.clicked.connect(self._force_all)
        top_row.addWidget(self.btn_force_all)
        layout.addLayout(top_row)

        self.status_label = QLabel("Loading…")
        layout.addWidget(self.status_label)

        self.table = QTableWidget(0, 6)
        self.table.setHorizontalHeaderLabels(["Key", "Deck", "Status", local_source, "KelmaSync", "Actions"])
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(4, QHeaderView.ResizeMode.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(5, QHeaderView.ResizeMode.ResizeToContents)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.cellDoubleClicked.connect(self._show_row_detail)
        layout.addWidget(self.table)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        close_button = buttons.button(QDialogButtonBox.StandardButton.Close)
        self.continue_button = close_button
        if reconcile_mode:
            close_button.setText("Finish review")
        buttons.rejected.connect(self.accept if reconcile_mode else self.reject)
        layout.addWidget(buttons)

        self._diff = None
        self._progress_signal.connect(self._on_progress)
        self._load()

    def _on_progress(self, text: str) -> None:
        self.status_label.setText(text)

    def _load(self) -> None:
        """Start comparison without blocking/re-entering Qt's UI thread."""
        global _V2_ACTIVE_ACTION
        blocked = _v2_active_message()
        if blocked:
            self._on_progress(f"⚠ {blocked}")
            self.btn_accept_all.setEnabled(False)
            self.btn_force_all.setEnabled(False)
            return
        try:
            self._on_progress("Connecting…")
            client = _v2_client_or_login()
        except Exception as err:  # noqa: BLE001
            self._on_progress(f"⚠ Login error: {err}")
            return
        if client is None:
            self._on_progress("Not signed in. Use Kelma → KelmaSync login/server… to sign in.")
            return
        # A KelmaSync profile syncs its whole collection.
        deck_names = None

        self._client = client
        _V2_ACTIVE_ACTION = "compare"
        self.btn_accept_all.setEnabled(False)
        self.btn_force_all.setEnabled(False)
        self.continue_button.setEnabled(False)
        self._on_progress("Scope: all decks")

        def progress(text: str) -> None:
            self._progress_signal.emit(text)

        def work():
            import time as _t
            from types import SimpleNamespace
            from kelma_sync_v2 import anki_local
            from kelma_sync_v2.content_sync import _scope_server_manifest_to_decks
            from kelma_sync_v2.full_diff import _diff_keyed

            progress("Contacting server…")
            t0 = _t.time()
            server = client.manifest()
            server = _scope_server_manifest_to_decks(
                client, server, deck_names, progress=progress
            )
            progress(
                f"Server: {len(server.get('notes', []))} notes, "
                f"{len(server.get('cards', []))} cards, "
                f"{len(server.get('notetypes', []))} notetypes, "
                f"{len(server.get('decks', []))} decks ({_t.time()-t0:.1f}s)"
            )
            local = anki_local.local_manifest(
                mw.col, deck_names=deck_names, progress=progress
            )
            comparison_ntids = {
                int(nt["notetype_id"]) for nt in local.get("notetypes", [])
            }
            comparison_ntids.update(
                int(note["notetype_id"])
                for note in server.get("notes", [])
                if note.get("notetype_id") is not None
            )
            server["notetypes"] = [
                nt for nt in server.get("notetypes", [])
                if int(nt.get("notetype_id", 0)) in comparison_ntids
            ]
            progress("Comparing notes…")
            notes = _diff_keyed(
                local.get("notes", []), server.get("notes", []), "guid"
            )
            progress("Comparing cards…")
            cards = _diff_keyed(
                local.get("cards", []), server.get("cards", []), "logical_key"
            )
            progress("Comparing notetypes…")
            notetypes = _diff_keyed(
                local.get("notetypes", []),
                server.get("notetypes", []),
                "notetype_id",
            )
            progress("Comparing decks…")
            decks = _diff_keyed(
                local.get("decks", []), server.get("decks", []), "name"
            )
            first_changed = 0
            for idx, entries in enumerate((notes, notetypes, decks, cards)):
                if any(entry.status != "in-sync" for entry in entries):
                    first_changed = idx
                    break
            total_changed = sum(
                1
                for entries in (notes, notetypes, decks, cards)
                for entry in entries
                if entry.status != "in-sync"
            )
            return SimpleNamespace(
                notes=notes,
                cards=cards,
                notetypes=notetypes,
                decks=decks,
                server_time=server.get("server_time", ""),
                first_changed=first_changed,
                total_changed=total_changed,
            )

        def done(future: Future) -> None:
            global _V2_ACTIVE_ACTION
            if _V2_ACTIVE_ACTION == "compare":
                _V2_ACTIVE_ACTION = None
            try:
                self.btn_accept_all.setEnabled(True)
                self.btn_force_all.setEnabled(True)
                self.continue_button.setEnabled(True)
            except RuntimeError:
                # The user closed the dialog while its worker was finishing.
                return
            try:
                loaded = future.result()
            except Exception as err:  # noqa: BLE001
                self._on_progress(f"⚠ Compare failed: {err}")
                tooltip(f"KelmaSync compare failed: {err}")
                return
            self._diff = loaded
            self.resource_combo.setCurrentIndex(loaded.first_changed)
            if loaded.total_changed == 0:
                try:
                    _mark_service_synced_for_badges(consts.KELMA)
                    self._on_progress("Everything matches KelmaSync — badges reset.")
                except Exception:  # noqa: BLE001
                    pass
            else:
                self._on_progress("Building table…")
            try:
                self._populate()
            except Exception as err:  # noqa: BLE001
                self._on_progress(f"⚠ Failed to render: {err}")

        mw.taskman.run_in_background(work, done, uses_collection=True)

    def _resource_key(self) -> str:
        return {0: "notes", 1: "notetypes", 2: "decks", 3: "cards"}.get(
            self.resource_combo.currentIndex(), "notes"
        )

    def _current_entries(self) -> list:
        if self._diff is None:
            return []
        key = self._resource_key()
        return getattr(self._diff, key, [])

    def _changed_entries(self) -> list:
        return [e for e in self._current_entries() if e.status != "in-sync"]

    def _populate(self) -> None:
        if self._diff is None:
            return
        entries = self._current_entries()
        changed = self._changed_entries()
        total = len(entries)
        # Only render changed rows (text-only). Rendering thousands of per-row
        # button widgets freezes Qt; instead select rows and use the top
        # Accept/Force buttons.
        self._rows = changed
        self.status_label.setText(
            f"{total} total · {len(changed)} changed — select rows, then choose which source wins"
        )
        # Cap rendered rows so a huge diff (e.g. thousands of local-only cards)
        # doesn't freeze Qt. The batch actions still operate on all changed.
        cap = 2000
        shown = changed[:cap]
        deck_map = _build_deck_map(mw.col, self._resource_key())
        self.table.setSortingEnabled(False)
        self.table.setUpdatesEnabled(False)
        try:
            self.table.setRowCount(len(shown))
            for i, entry in enumerate(shown):
                self.table.setItem(i, 0, QTableWidgetItem(entry.key[:60]))
                self.table.setItem(i, 1, QTableWidgetItem(deck_map.get(entry.key, "—")))
                self.table.setItem(i, 2, QTableWidgetItem(entry.status))
                self.table.setItem(i, 3, QTableWidgetItem(_diff_local_preview(entry)))
                self.table.setItem(i, 4, QTableWidgetItem(_diff_server_preview(entry)))
        finally:
            self.table.setUpdatesEnabled(True)
        if len(changed) > cap:
            self.status_label.setText(
                f"{total} total · {len(changed)} changed (showing first {cap}) — "
                f"use a source button above to resolve everything"
            )

    def _selected_entries(self) -> list:
        rows = {idx.row() for idx in self.table.selectedIndexes()}
        return [self._rows[r] for r in sorted(rows) if 0 <= r < len(self._rows)]

    def _show_row_detail(self, row: int, _col: int = 0) -> None:
        if not hasattr(self, "_rows") or row < 0 or row >= len(self._rows):
            return
        entry = self._rows[row]
        try:
            html = _v2_entry_detail_html(mw.col, self._client, entry)
        except Exception as err:  # noqa: BLE001
            html = f"<h3>Failed to build diff</h3><pre>{_esc(str(err))}</pre>"
        dlg = QDialog(self)
        dlg.setWindowTitle(f"KelmaSync diff: {entry.key}")
        dlg.resize(920, 680)
        layout = QVBoxLayout(dlg)
        browser = QTextBrowser()
        browser.setOpenExternalLinks(False)
        browser.setHtml(html)
        layout.addWidget(browser)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(dlg.reject)
        layout.addWidget(buttons)
        dlg.exec()

    def _resolve_entries(self, entries: list, mode: str) -> None:
        """Resolve a batch of entries in the background, reloading once at end."""
        if not entries:
            tooltip("No changed rows selected.")
            return
        client = self._client
        self.status_label.setText(f"Resolving {len(entries)} item(s)…")
        self.btn_accept_all.setEnabled(False)
        self.btn_force_all.setEnabled(False)
        self.continue_button.setEnabled(False)

        def work():
            from kelma_sync_v2 import anki_apply, anki_local
            done = 0
            # Batch by resource type to avoid thousands of individual HTTP requests.
            guids = []
            card_ids = []
            notetype_ids = []
            deck_names_list = []
            for entry in entries:
                if mode == "accept":
                    if entry.resource == "guid":
                        guids.append(entry.key)
                    elif entry.resource == "notetype_id":
                        notetype_ids.append(int(entry.key))
                    elif entry.resource == "name":
                        deck_names_list.append(entry.key)
                    elif entry.resource in {"card_id", "logical_key"}:
                        cid = int((entry.server or {}).get("card_id") or entry.key)
                        card_ids.append(cid)
                else:  # force (push local to server)
                    # Batch-push local records in one operation per type.
                    pass
            # Batch-pull server resources.
            if guids or card_ids or notetype_ids or deck_names_list:
                resp = client.batch_pull(
                    notes=guids, cards=card_ids,
                    notetypes=notetype_ids, decks=deck_names_list,
                )
                for record in resp.get("notes", []):
                    try: anki_apply.apply_note(mw.col, record); done += 1
                    except Exception: pass
                for record in resp.get("cards", []):
                    try: anki_apply.apply_card(mw.col, record); done += 1
                    except Exception: pass
                for record in resp.get("notetypes", []):
                    try: anki_apply.apply_notetype(mw.col, record); done += 1
                    except Exception: pass
                for record in resp.get("decks", []):
                    try: anki_apply.apply_deck(mw.col, record); done += 1
                    except Exception: pass
            # Batch-push local resources for force mode.
            if mode != "accept":
                payload = {"notes": [], "cards": [], "notetypes": [], "decks": []}
                for entry in entries:
                    if entry.resource == "guid":
                        rec = anki_local.note_record(mw.col, entry.key)
                        if rec:
                            payload["notes"].append({"guid": entry.key, "notetype_id": rec["notetype_id"], "fields": rec["fields"], "tags": rec["tags"], "client_modified_at": rec["client_modified_at"], "base_checksum": ""})
                    elif entry.resource == "notetype_id":
                        rec = anki_local.notetype_record(mw.col, int(entry.key))
                        if rec:
                            payload["notetypes"].append({"notetype_id": int(entry.key), "name": rec["name"], "definition": rec["definition"], "client_modified_at": rec["client_modified_at"], "base_checksum": ""})
                    elif entry.resource == "name":
                        rec = anki_local.deck_record(mw.col, entry.key)
                        if rec:
                            payload["decks"].append({"name": entry.key, "config": rec["config"], "client_modified_at": rec["client_modified_at"], "base_checksum": ""})
                    elif entry.resource in {"card_id", "logical_key"}:
                        cid = int((entry.local or {}).get("card_id") or entry.key)
                        rec = anki_local.card_record(mw.col, cid)
                        if rec:
                            payload["cards"].append({
                                "card_id": cid,
                                "note_guid": rec["note_guid"],
                                "deck_name": rec["deck_name"],
                                "ord": rec["ord"],
                                "scheduling": rec["scheduling"],
                                "study_state": rec["study_state"],
                                "study_state_client_modified_at": rec[
                                    "study_state_client_modified_at"
                                ],
                                "client_modified_at": rec["client_modified_at"],
                            })
                # Push in 3000-item batches per resource type.
                for kind in ("notetypes", "decks", "notes", "cards"):
                    records = payload[kind]
                    for start in range(0, len(records), 3000):
                        chunk_payload = {"notes": [], "cards": [], "notetypes": [], "decks": []}
                        chunk_payload[kind] = records[start:start + 3000]
                        client.batch_push(chunk_payload, force=True)
                done += len(entries)
            elif mode == "accept":
                pass  # done already counted above
            return done

        def done_cb(future: Future) -> None:
            self.btn_accept_all.setEnabled(True)
            self.btn_force_all.setEnabled(True)
            self.continue_button.setEnabled(True)
            try:
                n = future.result()
            except Exception as err:  # noqa: BLE001
                self.status_label.setText(f"Resolve failed: {err}")
                return
            tooltip(f"Resolved {n} item(s).")
            # The resolved items now match KelmaSync (either side won — both
            # converged). Reset the badge baseline so pulled/pushed data does
            # not appear as +N pending local changes.
            try:
                _mark_service_synced_for_badges(consts.KELMA)
            except Exception:  # noqa: BLE001
                pass
            self._load()  # reload once

        mw.taskman.run_in_background(work, done_cb, uses_collection=True)

    def _accept_all(self) -> None:
        sel = self._selected_entries()
        self._resolve_entries(sel if sel else self._changed_entries(), "accept")

    def _force_all(self) -> None:
        sel = self._selected_entries()
        self._resolve_entries(sel if sel else self._changed_entries(), "force")


def _diff_local_preview(entry) -> str:
    l = entry.local
    if l is None:
        return "(missing)"
    return _entry_preview(l)


def _build_deck_map(col, resource_key: str) -> dict[str, str]:
    """Build a {diff key: deck_name} map for notes/cards/decks."""
    out: dict[str, str] = {}
    try:
        if resource_key in {"notes", "guid"}:
            rows = col.db.all(
                "SELECT DISTINCT n.guid, d.name "
                "FROM notes n JOIN cards c ON c.nid = n.id "
                "JOIN decks d ON d.id = c.did WHERE n.guid != ''"
            )
            for guid, name in rows:
                out[str(guid)] = str(name)
        elif resource_key in {"cards", "card_id", "logical_key"}:
            rows = col.db.all(
                "SELECT n.guid, c.ord, d.name FROM cards c "
                "JOIN notes n ON n.id = c.nid JOIN decks d ON d.id = c.did "
                "WHERE n.guid != ''"
            )
            for guid, ord_, name in rows:
                out[f"{guid}:{int(ord_ or 0)}"] = str(name)
        elif resource_key in {"decks", "name"}:
            for d in col.decks.all_names_and_ids():
                out[str(d.name)] = str(d.name)
    except Exception:  # noqa: BLE001
        pass
    return out


def _diff_server_preview(entry) -> str:
    s = entry.server
    if s is None:
        return "(missing)"
    return _entry_preview(s)


def _entry_preview(record: dict) -> str:
    """Short preview of a manifest entry's content."""
    if "guid" in record or "checksum" in record and "modified_at" in record and len(record) <= 4:
        # Manifest entry: show timestamp + checksum suffix
        ts = record.get("modified_at", "")
        cs = record.get("checksum", "")[:8]
        return f"{ts} · {cs}" if cs else str(ts)
    return str(record)[:120]


def _json_pretty(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, indent=2, default=str)


def _html_pre_diff(title: str, local_text: str, server_text: str) -> str:
    l_html, s_html = _render_field_diff(local_text, server_text)
    return (
        f"<h3>{_esc(title)}</h3>"
        "<table width='100%' cellspacing='0' cellpadding='8'>"
        "<tr><th align='left'>Local</th><th align='left'>Server</th></tr>"
        f"<tr><td valign='top' width='50%' style='background:#171717'>{l_html}</td>"
        f"<td valign='top' width='50%' style='background:#171717'>{s_html}</td></tr>"
        "</table>"
    )


def _v2_entry_detail_html(col, client, entry) -> str:
    from kelma_sync_v2 import anki_local

    kind = entry.resource
    title = f"{entry.status}: {entry.key}"
    local_name = "Local collection"
    publish_text = "The chosen result is kept between this local collection and KelmaSync."
    parts = [
        f"<h2>{_esc(title)}</h2>",
        f"<p><b>Choose the canonical source:</b> KelmaSync overwrites {local_name}; "
        f"{local_name} overwrites KelmaSync. {publish_text}</p>",
    ]

    if kind == "guid":
        local = anki_local.note_record(col, entry.key) if entry.local else None
        server = client.get_note(entry.key) if entry.server else None
        lf = (local or {}).get("fields") or []
        sf = (server or {}).get("fields") or []
        n = max(len(lf), len(sf))
        for i in range(n):
            parts.append(_html_pre_diff(f"Field {i + 1}", str(lf[i] if i < len(lf) else ""), str(sf[i] if i < len(sf) else "")))
        parts.append(_html_pre_diff("Tags", " ".join((local or {}).get("tags") or []), " ".join((server or {}).get("tags") or [])))
        parts.append(_html_pre_diff("Notetype", str((local or {}).get("notetype_id", "")), str((server or {}).get("notetype_id", ""))))
        return "".join(parts)

    if kind in {"card_id", "logical_key"}:
        local_cid = int((entry.local or {}).get("card_id") or entry.key)
        server_cid = int((entry.server or {}).get("card_id") or entry.key)
        local = anki_local.card_record(col, local_cid) if entry.local else None
        server = client.get_card(server_cid) if entry.server else None
        for field in ("note_guid", "deck_name", "ord"):
            parts.append(_html_pre_diff(field, str((local or {}).get(field, "")), str((server or {}).get(field, ""))))
        parts.append(_html_pre_diff("Scheduling", _json_pretty((local or {}).get("scheduling") or {}), _json_pretty((server or {}).get("scheduling") or {})))
        return "".join(parts)

    if kind == "notetype_id":
        ntid = int(entry.key)
        local = anki_local.notetype_record(col, ntid) if entry.local else None
        server = client.get_notetype(ntid) if entry.server else None
        parts.append(_html_pre_diff("Name", str((local or {}).get("name", "")), str((server or {}).get("name", ""))))
        parts.append(_html_pre_diff("Definition", _json_pretty((local or {}).get("definition") or {}), _json_pretty((server or {}).get("definition") or {})))
        return "".join(parts)

    if kind == "name":
        local = anki_local.deck_record(col, entry.key) if entry.local else None
        server = client.get_deck(entry.key) if entry.server else None
        parts.append(_html_pre_diff("Deck config", _json_pretty((local or {}).get("config") or {}), _json_pretty((server or {}).get("config") or {})))
        return "".join(parts)

    parts.append(_html_pre_diff("Raw manifest", _json_pretty(entry.local or {}), _json_pretty(entry.server or {})))
    return "".join(parts)


class V2SettingsDialog(QDialog):
    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("KelmaSync settings")
        cfg = config.get()
        layout = QVBoxLayout(self)
        grid = QGridLayout()
        layout.addLayout(grid)

        endpoint_url = cfg.get("v2_url", consts.DEFAULT_V2_URL)
        self.endpoint = QWidget()
        endpoint_row = QHBoxLayout(self.endpoint)
        endpoint_row.setContentsMargins(0, 0, 0, 0)
        endpoint_label = QLabel(f"{sync_server.label(endpoint_url)} ({endpoint_url})")
        endpoint_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        change_endpoint = QPushButton("Change…")
        change_endpoint.clicked.connect(self._change_server)
        endpoint_row.addWidget(endpoint_label, 1)
        endpoint_row.addWidget(change_endpoint)
        self.username = QLineEdit(cfg.get("v2_username", ""))
        self.label = QLineEdit(cfg.get("v2_client_label", "Anki plugin"))
        self.last = QLabel(cfg.get("v2_last_server_time", "") or "(none)")
        self.token = QLabel("saved" if cfg.get("v2_token") else "not logged in")
        self.scheduling_mode = QComboBox()
        self.scheduling_mode.addItem("Server FSRS schedule", "server_fsrs")
        self.scheduling_mode.addItem("Local Anki schedule", "local_anki")
        mode = cfg.get("v2_scheduling_mode", "server_fsrs")
        self.scheduling_mode.setCurrentIndex(1 if mode == "local_anki" else 0)

        for row, (name, widget) in enumerate([
            ("Server", self.endpoint),
            ("Account email or username", self.username),
            ("Client label", self.label),
            ("Token", self.token),
            ("Last server time", self.last),
            ("Scheduling source", self.scheduling_mode),
        ]):
            grid.addWidget(QLabel(name), row, 0)
            grid.addWidget(widget, row, 1)

        deletion_box = QGroupBox("Server deletion protection")
        deletion_layout = QVBoxLayout(deletion_box)
        deletion_help = QLabel(
            "More than 100 server deletions are blocked unless you explicitly approve one sync."
        )
        deletion_help.setWordWrap(True)
        deletion_layout.addWidget(deletion_help)
        self.allow_large_deletes = QCheckBox(
            "Allow more than 100 KelmaSync deletions on the next successful sync"
        )
        self.allow_large_deletes.setChecked(bool(cfg.get("v2_allow_large_deletes", False)))
        deletion_layout.addWidget(self.allow_large_deletes)
        layout.addWidget(deletion_box)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self._save)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _change_server(self) -> None:
        self.reject()
        _open_sync_server_dialog()

    def _save(self) -> None:
        cfg = config.get()
        cfg["v2_username"] = self.username.text().strip()
        cfg["v2_client_label"] = self.label.text().strip() or "Anki plugin"
        cfg["v2_allow_large_deletes"] = self.allow_large_deletes.isChecked()
        cfg["v2_scheduling_mode"] = self.scheduling_mode.currentData() or "server_fsrs"
        config.save(cfg)
        tooltip("KelmaSync v2 settings saved.")
        self.accept()


class SyncServerDialog(QDialog):
    """Choose the KelmaSync server for the current profile.

    Each profile keeps its own server and sign-in. Switching signs this profile
    out and resets what it knew about the old server; the collection stays.
    """

    def __init__(self, parent=None) -> None:
        super().__init__(parent or mw)
        self.setWindowTitle("Sync server")
        self.setMinimumWidth(500)
        cfg = config.get()
        self._current = sync_server.normalize(cfg.get("v2_url") or consts.DEFAULT_V2_URL)
        profile = _esc(str(getattr(mw.pm, "name", "") or ""))

        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 16, 18, 14)
        layout.setSpacing(8)
        layout.addWidget(_brand_header("Sync server"))
        intro = QLabel(
            f"Choose where profile <b>“{profile}”</b> syncs. Every Anki profile has "
            "its own server and sign-in, so another profile can use a different one."
        )
        intro.setWordWrap(True)
        layout.addWidget(intro)

        self.kelma = QRadioButton(f"Kelma  ({sync_server.host(consts.DEFAULT_V2_URL)})")
        self.custom = QRadioButton("Another KelmaSync server")
        layout.addWidget(self.kelma)
        layout.addWidget(self.custom)
        row = QHBoxLayout()
        row.setContentsMargins(24, 0, 0, 0)
        self.url = QLineEdit("" if sync_server.is_default(self._current) else self._current)
        self.url.setPlaceholderText("https://sync.example.org")
        self.check_button = QPushButton("Check")
        self.check_button.clicked.connect(self._check)
        row.addWidget(self.url, 1)
        row.addWidget(self.check_button)
        layout.addLayout(row)
        self.status = QLabel("")
        self.status.setWordWrap(True)
        self.status.setContentsMargins(24, 0, 0, 0)
        layout.addWidget(self.status)

        note = QLabel(
            "<span style='color:#888'>Accounts on a self-hosted server are created by "
            "whoever runs it. Switching signs this profile out; your cards stay on this "
            "computer and the next sync merges them with that account.</span>"
        )
        note.setWordWrap(True)
        layout.addWidget(note)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel
        )
        self.save_button = buttons.button(QDialogButtonBox.StandardButton.Save)
        self.save_button.setMinimumWidth(
            self.save_button.fontMetrics().horizontalAdvance("Switch server") + 40
        )
        buttons.accepted.connect(self._save)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

        (self.kelma if sync_server.is_default(self._current) else self.custom).setChecked(True)
        self.kelma.toggled.connect(self._update)
        self.url.textChanged.connect(self._update)
        self._update()

    def _chosen(self) -> str:
        if self.kelma.isChecked():
            return consts.DEFAULT_V2_URL
        return sync_server.normalize(self.url.text())

    def _update(self) -> None:
        custom = self.custom.isChecked()
        self.url.setEnabled(custom)
        self.check_button.setEnabled(custom)
        try:
            chosen = self._chosen()
        except ValueError:
            chosen = None
        self.save_button.setText("Save" if chosen in (None, self._current) else "Switch server")
        if chosen and sync_server.is_unencrypted(chosen) and not sync_server.is_local(chosen):
            self._set_status("⚠ http:// is not encrypted; passwords and cards would be sent in the clear.", "#b45309")
        else:
            self._set_status("")

    def _set_status(self, text: str, color: str = "") -> None:
        self.status.setText(f"<span style='color:{color}'>{_esc(text)}</span>" if color else _esc(text))

    def _check(self) -> bool:
        try:
            url = self._chosen()
        except ValueError as err:
            self._set_status(str(err), "#b91c1c")
            return False
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            sync_server.check(url)
        except sync_server.ServerCheckError as err:
            self._set_status(str(err), "#b91c1c")
            return False
        finally:
            QApplication.restoreOverrideCursor()
        self._set_status(f"✓ {sync_server.label(url)} is a KelmaSync server.", "#16a34a")
        return True

    def _save(self) -> None:
        if _V2_ACTIVE_ACTION:
            self._set_status(_v2_active_message() or "Wait for synchronization to finish.", "#b91c1c")
            return
        try:
            url = self._chosen()
        except ValueError as err:
            self._set_status(str(err), "#b91c1c")
            return
        if url == self._current:
            self.reject()
            return
        if not self._check():
            if not askUser(
                "That address did not answer like a KelmaSync server. Use it anyway?",
                parent=self,
                defaultno=True,
            ):
                return
        old_name, new_name = sync_server.label(self._current), sync_server.label(url)
        if not askUser(
            f"Switch profile “{mw.pm.name}” from {old_name} to {new_name}?\n\n"
            f"This signs the profile out of {old_name}. Your cards stay on this "
            f"computer. The next sync uploads them to your account on {new_name} "
            "and merges them with anything already there. Nothing is deleted on "
            "either server.",
            parent=self,
        ):
            return
        switch_sync_server(url)
        self.accept()


def switch_sync_server(url: str) -> None:
    """Point the current profile at `url`: signed out, with no old-server state."""
    config.save(sync_server.switched_account(config.get(), url))
    try:
        sync_server.reset_server_state(mw.pm.profileFolder(), mw.col)
    except Exception as err:  # noqa: BLE001 - state files are rebuilt by the next sync
        print(f"Kelma: resetting server state failed: {err}")
    deckbadges.invalidate_sizes()
    try:
        mw.deckBrowser.refresh()
    except Exception:  # noqa: BLE001
        pass
    tooltip(f"This profile now syncs with {sync_server.label(url)}. Sign in to sync.")


def _open_sync_server_dialog() -> None:
    if _V2_ACTIVE_ACTION:
        tooltip(_v2_active_message() or "Wait for synchronization to finish.")
        return
    if not config.kelmasync_only() and _current_account_provider() != accounts.KELMA:
        tooltip("This profile syncs with AnkiWeb. Open your Kelma profile to choose its server.")
        return
    if SyncServerDialog(mw).exec():
        # Offer the sign-in for the new server right away.
        _v2_client_or_login()


def _mark_service_synced_for_badges(service: str) -> None:
    """Reset the pending-change badge after a confirmed pull/publish."""
    st = state.load()
    path = config.get().get("v2_url", "") if service == consts.KELMA else "AnkiWeb"
    state.mark_synced(st, service, path, mw.col)
    state.save(st)
    deckbadges.invalidate_sizes()
    # Always refresh — the deck browser may not be the current state during a
    # sync (a progress dialog is showing), but when the user returns to it,
    # the cached render would still show stale +N badges.
    try:
        mw.deckBrowser.refresh()
    except Exception:  # noqa: BLE001 - badge refresh is best-effort
        pass


def _v2_forget_login() -> None:
    cfg = config.get()
    cfg["v2_token"] = ""
    cfg["v2_client_id"] = ""
    cfg["v2_last_server_time"] = ""
    cfg["v2_cursor_url"] = ""
    config.save(cfg)
    tooltip("KelmaSync v2 login/checkpoint cleared.")


class V2SyncProgressDialog(QDialog):
    """Live sync log. `progress()` may be called from any thread.

    Lines are buffered and rendered in batches on a timer from the UI thread;
    the slot never pumps the event loop, so a flood of progress lines cannot
    re-enter it (which overflowed Anki's 1 MB main-thread stack on Windows).
    """

    FLUSH_INTERVAL_MS = 100
    MAX_LOG_LINES = 5000

    _wake = pyqtSignal()
    _done = pyqtSignal(str, bool)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("KelmaSync progress")
        self.resize(720, 420)
        self._buffer = progress_log.ProgressBuffer()
        layout = QVBoxLayout(self)
        self.status = QLabel("Starting sync…")
        # Progress text can contain filenames with "<"; never parse it as HTML.
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.status)
        # Plain text is far cheaper to lay out than QTextBrowser's rich text,
        # and the block cap keeps memory bounded on very large syncs.
        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setMaximumBlockCount(self.MAX_LOG_LINES)
        layout.addWidget(self.log)
        self._flush_timer = QTimer(self)
        self._flush_timer.setSingleShot(True)
        self._flush_timer.setInterval(self.FLUSH_INTERVAL_MS)
        self._flush_timer.timeout.connect(self._flush)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        self.close_btn = buttons.button(QDialogButtonBox.StandardButton.Close)
        # Closing only hides the details; the work carries on in the background.
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        # Always queued: the wake-up only schedules a timer on the UI thread.
        self._wake.connect(self._schedule_flush, Qt.ConnectionType.QueuedConnection)
        self._done.connect(self._finish)

    def progress(self, text: str) -> None:
        # Thread-safe; at most one queued signal per flush, however many lines.
        if self._buffer.push(text):
            self._wake.emit()

    def complete(self, text: str, ok: bool = True) -> None:
        self._done.emit(text, ok)

    def _schedule_flush(self) -> None:
        if not self._flush_timer.isActive():
            self._flush_timer.start()

    def _flush(self) -> None:
        lines, dropped = self._buffer.drain()
        if not lines and not dropped:
            return
        if lines:
            self.status.setText(lines[-1][1])
        self._append_plain(progress_log.format_lines(lines, dropped))

    def _append_plain(self, lines: list[str]) -> None:
        """Append lines in a single edit (follows the tail when at the bottom)."""
        self.log.appendPlainText("\n".join(lines))

    def _finish(self, text: str, ok: bool) -> None:
        self._flush_timer.stop()
        self._flush()
        prefix = "✅" if ok else "⚠"
        self.status.setText(f"{prefix} {text}")
        self._append_plain(progress_log.format_lines([(self._buffer.elapsed(), f"{prefix} {text}")], 0))
        self.close_btn.setEnabled(True)
        # Refresh the deck browser so badges reflect the just-completed sync,
        # even if the progress dialog is still visible when the user closes it.
        try:
            mw.deckBrowser.refresh()
        except Exception:  # noqa: BLE001
            pass


def _kelma_desktop_sync_menu() -> None:
    """Sync menu for KelmaDesktop, where every profile is a KelmaSync account."""
    cfg = config.get()
    menu = QMenu(mw)
    menu.setStyleSheet("QMenu::item { padding-left: 18px; padding-right: 18px; padding-top: 5px; padding-bottom: 5px; } QMenu::item:selected { background-color: rgba(255,255,255,0.12); }")
    if branding.logo_enabled():
        menu.setIcon(branding.star_icon())

    container = QWidget()
    box = QVBoxLayout(container)
    box.setContentsMargins(0, 8, 0, 4)
    box.setSpacing(4)
    box.addWidget(_brand_header("KelmaSync"))
    container.setMinimumWidth(360)
    status = "logged in" if cfg.get("v2_token") else "not logged in"
    endpoint = cfg.get("v2_url") or consts.DEFAULT_V2_URL
    user = cfg.get("v2_username") or "(no username saved)"
    active = _v2_active_message()
    active_html = f"<br><span style='color:#d98'>⚠ {active}</span>" if active else ""
    status_label = QLabel(
        f"<b>{status}</b> · {user}<br>"
        f"<span style='color:#888'>{endpoint}</span>{active_html}"
    )
    status_wrap = QWidget()
    status_layout = QHBoxLayout(status_wrap)
    status_layout.setContentsMargins(18, 0, 18, 0)
    status_layout.addWidget(status_label)
    box.addWidget(status_wrap)
    wa = QWidgetAction(menu)
    wa.setDefaultWidget(container)
    menu.addAction(wa)
    menu.addSeparator()

    menu.setMinimumWidth(380)
    act_kelma = menu.addAction("Sync KelmaSync")
    act_compare = menu.addAction("Compare everything…")
    if _V2_ACTIVE_ACTION:
        act_kelma.setEnabled(False)
        act_compare.setEnabled(False)
    menu.addSeparator()
    act_server = menu.addAction(f"Sync server: {sync_server.label(endpoint)}…")
    act_v2_settings = menu.addAction("KelmaSync account settings…")
    act_forget = menu.addAction("Forget login")

    chosen = menu.exec(QCursor.pos())
    if chosen is None:
        return
    if chosen is act_kelma:
        _v2_sync_kelma()
    elif chosen is act_compare:
        V2FullDiffDialog(mw).exec()
    elif chosen is act_server:
        _open_sync_server_dialog()
    elif chosen is act_v2_settings:
        V2SettingsDialog(mw).exec()
    elif chosen is act_forget:
        _v2_forget_login()


def _v2_compare_or_onboard() -> None:
    if _current_account_provider() == accounts.KELMA:
        V2FullDiffDialog(mw).exec()
    else:
        tooltip("Use Anki's native sync status for this AnkiWeb account, or Merge to compare collections.")


def _sync_current_account() -> None:
    if _current_account_provider() == accounts.KELMA:
        _v2_sync_kelma()
    elif _orig_sync:
        _orig_sync()


# -----------------------------------------------------------------------------
# The Kelma profile and switching between AnkiWeb and Kelma
# -----------------------------------------------------------------------------
def _switch_to_profile(name: str, then=None) -> None:
    """Close the open profile and open `name`, then run `then`."""
    if name == mw.pm.name:
        if then:
            then()
        return

    def open_profile() -> None:
        mw.pm.openProfile(name)
        mw.loadProfile(then if mw.pm.name == name else None)

    mw.unloadProfile(open_profile)


def _create_profile(name: str, provider: str) -> None:
    mw.pm.create(name)
    accounts.set_provider(mw.pm.base, name, provider)


def _ensure_kelma_profile() -> None:
    """Add a "Kelma" profile for the Kelma account the first time we run."""
    if config.kelmasync_only() or config.get_global("kelma_profile_created"):
        return
    records = accounts.load_registry(mw.pm.base)
    profiles = list(mw.pm.profiles())
    if accounts.kelma_profile(records, profiles) is None:
        name = accounts.unused_profile_name(profiles, accounts.KELMA_PROFILE_NAME)
        _create_profile(name, accounts.KELMA)
        QTimer.singleShot(
            1500,
            lambda: tooltip(
                f"Added a “{name}” profile for your Kelma account. "
                "Click Sync to switch to it.",
                period=8000,
            ),
        )
    config.set_global("kelma_profile_created", True)


def _remember_ankiweb_profile() -> None:
    if mw.pm.name and _current_account_provider() == accounts.ANKIWEB:
        config.set_global("last_ankiweb_profile", mw.pm.name)


def _apply_kelma_queue_rules() -> None:
    """Today's counts as Kelma Review shows them, in KelmaSync profiles: cards
    waiting for their prerequisites held back first, then the daily limits."""
    if mw.col is None or _V2_ACTIVE_ACTION or _current_account_provider() != accounts.KELMA:
        return
    try:
        prerequisites.apply(mw.col)
    except Exception as err:  # noqa: BLE001 - holding back is a convenience
        print(f"Kelma prerequisites: {err}")
    try:
        if kelma_queue.apply(mw.col) and mw.state == "deckBrowser":
            mw.deckBrowser.refresh()
    except Exception as err:  # noqa: BLE001 - counts are a convenience
        print(f"Kelma daily limits: {err}")


def _install_kelma_queue_rules() -> None:
    gui_hooks.profile_did_open.append(_apply_kelma_queue_rules)
    day_changed = getattr(gui_hooks, "day_did_change", None)
    if day_changed is not None:
        day_changed.append(_apply_kelma_queue_rules)
    _apply_kelma_queue_rules()


def _redate_with_fsrs7(_reviewer, card, _ease) -> None:
    """FSRS-7 accounts: re-date the card just answered in the Kelma profile."""
    if mw.col is None or _current_account_provider() != accounts.KELMA:
        return
    try:
        from . import fsrs7_redate
        fsrs7_redate.redate_answered_card(mw.col, card.id)
    except Exception as err:  # noqa: BLE001 - Anki's own date stays until the next sync
        print(f"Kelma FSRS-7 re-date: {err}")


def _install_fsrs7_redate() -> None:
    gui_hooks.reviewer_did_answer_card.append(_redate_with_fsrs7)


def _install_prerequisites() -> None:
    gui_hooks.reviewer_did_answer_card.append(_follow_prerequisites)


def _follow_prerequisites(_reviewer, _card, _ease) -> None:
    """After an answer, cards that start or stop waiting for their prerequisites
    follow at once, within the answer's undo step (Undo reverts both)."""
    if mw.col is None or _current_account_provider() != accounts.KELMA:
        return
    try:
        step = int(mw.col.undo_status().last_step or 0)
        prerequisites.apply(mw.col, merge_into_undo_step=step or None)
    except Exception as err:  # noqa: BLE001 - the next sync or day change applies it
        print(f"Kelma prerequisites: {err}")


def _install_profile_tracking() -> None:
    gui_hooks.profile_did_open.append(_remember_ankiweb_profile)
    _remember_ankiweb_profile()


def _switch_account(provider: str) -> None:
    """Open the Kelma or AnkiWeb profile; switching to Kelma also syncs it."""
    if _V2_ACTIVE_ACTION:
        tooltip(_v2_active_message() or "Wait for synchronization to finish.")
        return
    records = accounts.load_registry(mw.pm.base)
    profiles = list(mw.pm.profiles())
    if provider == accounts.KELMA:
        target = accounts.kelma_profile(records, profiles)
        if target is None:
            target = accounts.unused_profile_name(profiles, accounts.KELMA_PROFILE_NAME)
            _create_profile(target, accounts.KELMA)
        # Signing in (if needed) and the first sync happen once it is open.
        _switch_to_profile(target, then=lambda: QTimer.singleShot(300, _v2_sync_kelma))
    else:
        target = accounts.ankiweb_profile(
            records, profiles, config.get_global("last_ankiweb_profile")
        )
        if target is None:
            target = accounts.unused_profile_name(profiles, accounts.ANKIWEB_PROFILE_NAME)
            _create_profile(target, accounts.ANKIWEB)
        _switch_to_profile(target)


def _other_account_label() -> str:
    if _current_account_provider() == accounts.KELMA:
        return "Switch to AnkiWeb account"
    return "Switch to Kelma account"


def _switch_to_other_account() -> None:
    _switch_account(
        accounts.ANKIWEB if _current_account_provider() == accounts.KELMA else accounts.KELMA
    )


_TOGGLE_COLORS = {accounts.ANKIWEB: "#2563eb", accounts.KELMA: "#16a34a"}
_TOGGLE_HOVER = {accounts.ANKIWEB: "#1d4ed8", accounts.KELMA: "#15803d"}


def _toggle_button(text: str, provider: str, checked: bool, side: str) -> QPushButton:
    button = QPushButton(text)
    button.setCheckable(True)
    button.setChecked(checked)
    button.setMinimumHeight(38)
    button.setMinimumWidth(130)
    button.setCursor(Qt.CursorShape.PointingHandCursor)
    radius = (
        "border-top-left-radius:8px;border-bottom-left-radius:8px;"
        if side == "left"
        else "border-top-right-radius:8px;border-bottom-right-radius:8px;"
    )
    color = _TOGGLE_COLORS[provider]
    button.setStyleSheet(
        f"QPushButton{{font-size:15px;font-weight:600;padding:6px 18px;"
        f"border:1px solid {color};{radius}background:transparent;color:{color};}}"
        f"QPushButton:checked{{background:{color};color:white;}}"
        f"QPushButton:hover:!checked{{background:rgba(127,127,127,0.12);}}"
    )
    return button


def _v2_sync_menu() -> None:
    """The Sync button: an AnkiWeb / Kelma account toggle and one Sync action."""
    if _V2_ACTIVE_ACTION == "sync":
        _show_sync_details()  # clicking Sync while it runs shows the details
        return
    if _V2_ACTIVE_ACTION:
        tooltip(_v2_active_message() or "A sync operation is already running.")
        return
    if config.kelmasync_only():
        _kelma_desktop_sync_menu()
        return

    on_kelma = _current_account_provider() == accounts.KELMA
    cfg = config.get()
    menu = QMenu(mw)
    picked: dict[str, str | None] = {"action": None}

    def pick(action: str) -> None:
        # Act after the menu's own event loop returns (a nested modal loop
        # started from inside it would freeze the UI).
        picked["action"] = action
        menu.close()

    panel = QWidget()
    box = QVBoxLayout(panel)
    box.setContentsMargins(14, 10, 14, 10)
    box.setSpacing(10)
    box.addWidget(_brand_header("Sync"))

    toggle = QHBoxLayout()
    toggle.setSpacing(0)
    ankiweb_button = _toggle_button("AnkiWeb", accounts.ANKIWEB, not on_kelma, "left")
    kelma_button = _toggle_button("Kelma", accounts.KELMA, on_kelma, "right")
    ankiweb_button.setToolTip("Use an AnkiWeb profile")
    kelma_button.setToolTip("Switch to your Kelma account")
    ankiweb_button.clicked.connect(
        lambda: pick("ankiweb") if on_kelma else ankiweb_button.setChecked(True)
    )
    kelma_button.clicked.connect(
        lambda: kelma_button.setChecked(True) if on_kelma else pick("kelma")
    )
    toggle.addWidget(ankiweb_button)
    toggle.addWidget(kelma_button)
    box.addLayout(toggle)

    if on_kelma:
        signed_in = bool(cfg.get("v2_token"))
        who = _esc(cfg.get("v2_username") or "signed in") if signed_in else "not signed in"
        server_url = cfg.get("v2_url") or consts.DEFAULT_V2_URL
        if sync_server.is_default(server_url):
            status_text = f"<b>Kelma account</b> · {who}"
        else:
            status_text = (
                f"<b>{_esc(sync_server.label(server_url))}</b> · {who}"
                "<br><span style='color:#888'>Self-hosted KelmaSync server</span>"
            )
        if mw.pm.name.casefold() != accounts.KELMA_PROFILE_NAME.casefold():
            status_text += f"<br><span style='color:#888'>Profile “{_esc(mw.pm.name)}”</span>"
        if not signed_in:
            primary_text = "Sign in and sync"
        else:
            primary_text = "Sync with Kelma" if sync_server.is_default(server_url) else "Sync now"
    else:
        user = str((getattr(mw.pm, "profile", None) or {}).get("syncUser") or "")
        who = _esc(user) if user else (
            "signed in" if config.has_native_ankiweb_auth() else "not signed in"
        )
        status_text = (
            f"<b>{_esc(mw.pm.name)}</b> · AnkiWeb · {who}<br>"
            "<span style='color:#888'>Kelma decks live in your Kelma account: "
            "switch to Kelma to sync them.</span>"
        )
        primary_text = "Sync with AnkiWeb"
    status = QLabel(status_text)
    status.setWordWrap(True)
    box.addWidget(status)

    primary = QPushButton(primary_text)
    primary.setMinimumHeight(36)
    primary.setDefault(True)
    primary.setCursor(Qt.CursorShape.PointingHandCursor)
    current = accounts.KELMA if on_kelma else accounts.ANKIWEB
    primary.setStyleSheet(
        f"QPushButton{{font-size:14px;font-weight:600;padding:8px 14px;border:none;"
        f"border-radius:8px;background:{_TOGGLE_COLORS[current]};color:white;}}"
        f"QPushButton:hover{{background:{_TOGGLE_HOVER[current]};}}"
    )
    primary.clicked.connect(lambda: pick("sync"))
    box.addWidget(primary)
    panel.setMinimumWidth(320)

    panel_action = QWidgetAction(menu)
    panel_action.setDefaultWidget(panel)
    menu.addAction(panel_action)
    menu.addSeparator()
    if on_kelma and mw.col is not None:
        try:
            from .kelma_sync_v2 import scheduler_settings
            algorithm = menu.addAction(scheduler_settings.algorithm_label(mw.col))
            algorithm.setEnabled(False)  # information: the account chooses it on kelma.tech or Kelma Review
        except Exception as err:  # noqa: BLE001 - a label must never break the menu
            print(f"Kelma scheduler label: {err}")
    details = menu.addAction("Last sync details…") if on_kelma and _SYNC_DIALOG is not None else None
    server_action = menu.addAction("Sync server…") if on_kelma else None
    redownload = menu.addAction("Delete and redownload media…") if on_kelma else None
    manage = menu.addAction("Accounts and collections…")
    transfer = menu.addAction("Transfer decks between accounts…")
    chosen = menu.exec(QCursor.pos())

    action = picked["action"]
    if action == "sync":
        _sync_current_account()
    elif action == "kelma":
        _switch_account(accounts.KELMA)
    elif action == "ankiweb":
        _switch_account(accounts.ANKIWEB)
    elif details is not None and chosen is details:
        _show_sync_details()
    elif server_action is not None and chosen is server_action:
        _open_sync_server_dialog()
    elif redownload is not None and chosen is redownload:
        _v2_delete_and_redownload_media()
    elif chosen is manage:
        AccountDialog(mw).exec()
    elif chosen is transfer:
        _merge_profile_into_current()


def run_kelma_desktop_sync() -> None:
    """Public bridge used by KelmaDesktop's core Sync button/shortcut."""
    _v2_sync_kelma()


def _v2_delete_and_redownload_media() -> None:
    """Delete referenced server-backed media and immediately restore it."""
    global _V2_ACTIVE_ACTION
    if _v2_active_message():
        tooltip(_v2_active_message() or "KelmaSync is busy.")
        return
    if not config.kelmasync_only() and _current_account_provider() != accounts.KELMA:
        tooltip("Media redownload is available only for KelmaSync accounts.")
        return
    client = _v2_client_or_login()
    if client is None:
        return
    if not askUser(
        "Delete and redownload KelmaSync media?\n\n"
        "This removes local media already backed by this KelmaSync account, "
        "then downloads fresh copies. Local-only files are retained.\n\n"
        "If the transfer is interrupted, run this action or Sync again to resume.",
        parent=mw,
    ):
        return

    from .kelma_sync_v2.media_sync import (
        delete_downloaded_media_for_redownload,
        sync_media_once,
    )

    _V2_ACTIVE_ACTION = "media-reset"
    dialog = V2SyncProgressDialog(mw)
    dialog.setWindowTitle("Redownload KelmaSync media")
    dialog.show()
    dialog.progress("Media redownload: fetching the server manifest…")
    deck_names = None  # a KelmaSync profile syncs its whole collection

    def work() -> dict[str, int]:
        manifest = client.manifest()
        removed, removed_bytes = delete_downloaded_media_for_redownload(
            mw.col,
            manifest,
            progress=dialog.progress,
            deck_names=deck_names,
        )
        media = sync_media_once(
            mw.col,
            client,
            server_manifest=manifest,
            progress=dialog.progress,
            deck_names=deck_names,
        )
        return {
            "removed": removed,
            "removed_bytes": removed_bytes,
            "downloaded": media.downloaded,
        }

    def done(future: Future) -> None:
        global _V2_ACTIVE_ACTION
        _V2_ACTIVE_ACTION = None
        try:
            result = future.result()
        except Exception as err:  # noqa: BLE001
            dialog.complete(
                f"Media redownload interrupted: {err}. Run Sync to resume completed work.",
                ok=False,
            )
            return
        deckbadges.invalidate_sizes()
        mw.reset()
        dialog.complete(
            f"Media redownload complete: deleted {result['removed']:,} local file(s) "
            f"({_fmt_gb(result['removed_bytes'])}), downloaded {result['downloaded']:,}.",
            ok=True,
        )

    mw.taskman.run_in_background(work, done, uses_collection=True)


def _v2_delete_and_restore_from_server() -> None:
    """Delete local Desktop content/media, preserve auth, then restore v2."""
    global _V2_ACTIVE_ACTION
    if _v2_active_message():
        tooltip(_v2_active_message() or "KelmaSync is busy.")
        return
    if not askUser(
        "Delete local data and restore from KelmaSync?\n\n"
        "This deletes all notes, cards, deck data, and media stored in KelmaDesktop, "
        "then downloads the server copy. Local reviews or edits that have not reached "
        "KelmaSync will be lost.\n\nA collection backup is created first. Your Kelma "
        "Immersion login is preserved.",
        parent=mw,
    ):
        return
    if _v2_client_or_login() is None:
        return

    _V2_ACTIVE_ACTION = "reset"
    dialog = V2SyncProgressDialog(mw)
    dialog.show()
    dialog.progress("Creating a collection backup before local reset…")

    def reset_work() -> dict[str, int]:
        mw.create_backup_now()
        col = mw.col
        note_ids = [int(value) for value in col.db.list("SELECT id FROM notes")]
        for start in range(0, len(note_ids), 1000):
            col.remove_notes(note_ids[start:start + 1000])

        # remove_notes normally removes every card; clean up any orphan rows.
        card_ids = [int(value) for value in col.db.list("SELECT id FROM cards")]
        if card_ids:
            col.remove_cards(card_ids)
        review_count = int(col.db.scalar("SELECT count(*) FROM revlog") or 0)
        col.db.execute("DELETE FROM revlog")

        deck_ids = [
            int(value)
            for value in col.db.list("SELECT id FROM decks WHERE id != 1")
        ]
        if deck_ids:
            col.decks.remove(deck_ids)

        media_dir = Path(col.media.dir())
        media_removed = 0
        if media_dir.exists():
            for path in media_dir.iterdir():
                if path.is_file():
                    path.unlink()
                    media_removed += 1
        # Native graves describe the reset, not deletions to publish elsewhere.
        col.db.execute("DELETE FROM graves")
        return {
            "notes": len(note_ids),
            "cards": len(card_ids),
            "reviews": review_count,
            "decks": len(deck_ids),
            "media": media_removed,
        }

    def reset_done(future: Future) -> None:
        global _V2_ACTIVE_ACTION
        try:
            removed = future.result()
        except Exception as err:  # noqa: BLE001
            _V2_ACTIVE_ACTION = None
            dialog.complete(f"Could not reset local KelmaDesktop data: {err}", ok=False)
            return
        cfg = config.get()
        cfg["v2_last_server_time"] = ""
        cfg["v2_allow_large_deletes"] = False
        config.save(cfg)
        _V2_ACTIVE_ACTION = None
        dialog.complete(
            "Local reset complete: "
            f"{removed['notes']} notes, {removed['cards']} remaining cards, "
            f"{removed['reviews']} reviews, {removed['decks']} decks, and "
            f"{removed['media']} files removed. "
            "Starting a fresh server restore…",
            ok=True,
        )
        _v2_sync_kelma()

    mw.taskman.run_in_background(reset_work, reset_done, uses_collection=True)


_SYNC_DIALOG = None  # details of the current/last background sync


def _set_sync_spinner(active: bool) -> None:
    try:
        mw.toolbar.set_sync_active(active)
    except Exception:  # noqa: BLE001 - toolbar not ready
        pass


def _keep_spinner_after_redraw(toolbar) -> None:
    # A toolbar redraw resets the icon from Anki's own media sync state.
    if _V2_ACTIVE_ACTION == "sync":
        try:
            toolbar.set_sync_active(True)
        except Exception:  # noqa: BLE001
            pass


def _show_sync_details() -> None:
    if _SYNC_DIALOG is None:
        tooltip("No Kelma sync has run in this session yet.")
        return
    _SYNC_DIALOG.show()
    _SYNC_DIALOG.raise_()
    _SYNC_DIALOG.activateWindow()


def _sync_summary(result) -> str:
    moved = sum(
        int(getattr(part, attr, 0) or 0)
        for part in (result.notes, result.cards, result.reviews)
        for attr in ("pushed", "pulled")
    ) + int(result.media.uploaded or 0) + int(result.media.downloaded or 0)
    if not moved and result.media.storage_full is None:
        return "Kelma: up to date"
    pieces = []
    for label, part in (("card", result.cards), ("note", result.notes), ("review", result.reviews)):
        count = int(part.pushed or 0) + int(part.pulled or 0)
        if count:
            pieces.append(f"{count} {label}{'' if count == 1 else 's'}")
    media = int(result.media.uploaded or 0) + int(result.media.downloaded or 0)
    if media:
        pieces.append(f"{media} media file{'' if media == 1 else 's'}")
    summary = "Kelma synced: " + ", ".join(pieces) if pieces else "Kelma: up to date"
    if result.media.storage_full is not None:
        summary += " · KelmaSync storage is full: new media waits. Click Sync for details."
    return summary


def _v2_sync_kelma() -> None:
    """Two-way sync of the current profile's collection with KelmaSync.

    Runs in the background: the toolbar's sync icon spins and a short note
    reports the result. Clicking Sync while it runs shows the details.
    """
    global _V2_ACTIVE_ACTION, _SYNC_DIALOG
    if not config.kelmasync_only() and _current_account_provider() != accounts.KELMA:
        tooltip("This collection is not assigned to a KelmaSync account.")
        return
    blocked = _v2_active_message()
    if blocked:
        if _V2_ACTIVE_ACTION == "sync":
            _show_sync_details()
        else:
            tooltip(f"KelmaSync: {blocked}")
        return
    client = _v2_client_or_login()
    if client is None:
        return
    try:
        from kelma_sync_v2.content_sync import DeletionSafetyError, ContentSyncConflict, sync_content_once
    except Exception as err:  # noqa: BLE001
        tooltip(f"KelmaSync v2 package import failed: {err}")
        return

    cfg = config.get()
    # The "changes since" checkpoint is only valid for the server that set it.
    cursor_url = str(cfg.get("v2_cursor_url") or "").rstrip("/")
    since = (cfg.get("v2_last_server_time") or None) if cursor_url in ("", client.endpoint) else None
    _V2_ACTIVE_ACTION = "sync"
    if _SYNC_DIALOG is not None:
        _SYNC_DIALOG.close()
    dlg = _SYNC_DIALOG = V2SyncProgressDialog(mw)
    dlg.setWindowTitle("Kelma sync details")
    dlg.progress("Local ↔ KelmaSync queued for all decks.")
    _set_sync_spinner(True)

    def finish(message: str, ok: bool, note: str | None = None) -> None:
        global _V2_ACTIVE_ACTION
        if _V2_ACTIVE_ACTION == "sync":
            _V2_ACTIVE_ACTION = None
        _set_sync_spinner(False)
        dlg.complete(message, ok=ok)
        if note:
            tooltip(note, period=4000 if ok else 8000)

    def _work():
        return sync_content_once(
            mw.col,
            client,
            since=since,
            deck_names=None,
            allow_large_deletes=bool(cfg.get("v2_allow_large_deletes", False)),
            newest_wins=True,
            accept_server_timestamp_truncation=True,
            scheduling_mode=cfg.get("v2_scheduling_mode", "server_fsrs"),
            progress=dlg.progress,
        )

    def _done(future: Future) -> None:
        try:
            result = future.result()
        except DeletionSafetyError as safety:
            finish(
                f"KelmaSync deletion protection stopped the sync: {safety}. "
                "If the deletions are intentional, open Kelma → KelmaSync login/server "
                "and approve large deletions for one sync.",
                ok=False,
            )
            _show_sync_details()  # needs a decision
            return
        except ContentSyncConflict as conflict:
            msg = f"{len(conflict.conflicts)} {conflict.resource} conflict(s). Choose which source wins."
            finish(msg, ok=False)
            V2FullDiffDialog(mw, reconcile_mode=True).exec()
            dlg.progress("Conflict review finished. Run sync once more to verify convergence.")
            return
        except Exception as err:  # noqa: BLE001
            # Even on failure, pulled data is in the collection. Update the
            # badge baseline so it doesn't show as +N pending.
            try:
                _mark_service_synced_for_badges(consts.KELMA)
            except Exception:  # noqa: BLE001
                pass
            finish(
                f"KelmaSync failed: {err}", ok=False,
                note=f"Kelma sync failed: {err}. Click Sync for details.",
            )
            return
        cfg2 = config.get()
        cfg2["v2_last_server_time"] = result.server_time
        cfg2["v2_cursor_url"] = client.endpoint
        cfg2["v2_allow_large_deletes"] = False
        config.save(cfg2)
        # Pulled scheduling/content is a synchronized update, not a local edit.
        _mark_service_synced_for_badges(consts.KELMA)
        msg = (
            f"tombstones {result.tombstones.applied}, "
            f"decks {result.decks.pushed}/{result.decks.pulled}, "
            f"notetypes {result.notetypes.pushed}/{result.notetypes.pulled}, "
            f"notes {result.notes.pushed}/{result.notes.pulled}, "
            f"cards {result.cards.pushed}/{result.cards.pulled}, "
            f"reviews {result.reviews.pushed}/{result.reviews.pulled}, "
            f"daily limits {result.reviews.study_days_pushed}/{result.reviews.study_days_applied}, "
            f"media {result.media.uploaded}/{result.media.downloaded}."
        )
        full = result.media.storage_full
        if full is not None:
            msg += " " + full.message
        finish(msg, ok=full is None, note=_sync_summary(result))

    try:
        mw.taskman.run_in_background(_work, _done, uses_collection=True)
    except Exception as err:  # noqa: BLE001
        finish(f"Could not start KelmaSync sync: {err}", ok=False, note=f"Kelma sync could not start: {err}")


# -----------------------------------------------------------------------------
# Menu
# -----------------------------------------------------------------------------
def _build_menu() -> None:
    """Build the Tools → Kelma menu."""
    menu = QMenu("&Kelma", mw)
    menu.setStyleSheet("QMenu::item { padding-left: 18px; padding-right: 18px; padding-top: 5px; padding-bottom: 5px; } QMenu::item:selected { background-color: rgba(255,255,255,0.12); }")
    if branding.logo_enabled():
        menu.setIcon(branding.star_icon())
    mw.form.menuTools.addMenu(menu)

    if config.kelmasync_only():
        act_sync = QAction("Sync KelmaSync", mw)
        # KelmaDesktop core owns StandardKey.Save so the shortcut works even if
        # add-on initialization is delayed and never becomes ambiguous.
        act_sync.setToolTip("Sync KelmaSync (Ctrl+S / Command+S)")
        act_sync.triggered.connect(run_kelma_desktop_sync)
        menu.addAction(act_sync)

        act_restore = QAction("Delete local data and restore from server…", mw)
        act_restore.setToolTip(
            "Back up, delete local KelmaDesktop content/media, and restore KelmaSync"
        )
        act_restore.triggered.connect(_v2_delete_and_restore_from_server)
        menu.addAction(act_restore)

        act_media_restore = QAction("Delete and redownload media…", mw)
        act_media_restore.triggered.connect(_v2_delete_and_redownload_media)
        menu.addAction(act_media_restore)
    else:
        act_sync = QAction("Sync current account", mw)
        act_sync.setShortcut(QKeySequence.StandardKey.Save)
        act_sync.setShortcutContext(Qt.ShortcutContext.ApplicationShortcut)
        act_sync.setToolTip("Sync only this profile's assigned account")
        act_sync.triggered.connect(_sync_current_account)
        menu.addAction(act_sync)

        act_switch = QAction(_other_account_label(), mw)
        act_switch.triggered.connect(_switch_to_other_account)
        menu.addAction(act_switch)
        menu.aboutToShow.connect(lambda: act_switch.setText(_other_account_label()))

        act_server = QAction("Sync server…", mw)
        act_server.setToolTip("Choose the KelmaSync server for this profile")
        act_server.triggered.connect(_open_sync_server_dialog)
        menu.addAction(act_server)

        act_media_restore = QAction("Delete and redownload KelmaSync media…", mw)
        act_media_restore.triggered.connect(_v2_delete_and_redownload_media)
        menu.addAction(act_media_restore)

        act_accounts = QAction("Accounts and collections…", mw)
        act_accounts.triggered.connect(lambda: AccountDialog(mw).exec())
        menu.addAction(act_accounts)

        act_merge = QAction("Transfer decks between accounts…", mw)
        act_merge.triggered.connect(_merge_profile_into_current)
        menu.addAction(act_merge)

    act_compare = QAction("Compare current account…", mw)
    act_compare.triggered.connect(_v2_compare_or_onboard)
    menu.addAction(act_compare)

    menu.addSeparator()

    act_v2_settings = QAction("KelmaSync account settings…", mw)
    act_v2_settings.triggered.connect(lambda: V2SettingsDialog(mw).exec())
    menu.addAction(act_v2_settings)

    act_logout = QAction("Forget KelmaSync login", mw)
    act_logout.triggered.connect(_v2_forget_login)
    menu.addAction(act_logout)

    menu.addSeparator()
    act_updates = QAction("Check for Kelma updates…", mw)
    act_updates.triggered.connect(lambda: updater.check_for_update(manual=True))
    menu.addAction(act_updates)
    _build_display_menu(menu)


def _build_display_menu(parent: QMenu) -> None:
    """A checkable submenu, auto-populated from the features registry, for
    toggling visual modifications (deck badges, and future ones)."""
    sub = QMenu("Display modifications", mw)
    parent.addMenu(sub)
    for feat in features.FEATURES:
        act = QAction(feat.label, mw)
        act.setCheckable(True)
        act.setChecked(features.enabled(feat.key))
        act.setToolTip(feat.description)
        act.toggled.connect(
            lambda checked, k=feat.key: _toggle_feature(k, checked)
        )
        sub.addAction(act)


def _toggle_feature(key: str, checked: bool) -> None:
    features.set_enabled(key, checked)
    # Re-render the main screen so the change shows immediately.
    try:
        mw.reset()
    except Exception:  # noqa: BLE001
        pass


_legacy_checked_profiles: set[str] = set()


def _install_legacy_copy_check() -> None:
    """Check this profile now and every profile opened later in the session."""
    gui_hooks.profile_did_open.append(_schedule_legacy_copy_check)
    _schedule_legacy_copy_check()


def _schedule_legacy_copy_check() -> None:
    QTimer.singleShot(2000, _offer_legacy_copy_cleanup)


def _offer_legacy_copy_cleanup() -> None:
    """Offer once to delete the hidden copies left by dual-sync releases."""
    if mw is None or mw.col is None:
        return
    profile_dir = paths.profile_dir()
    if profile_dir in _legacy_checked_profiles:
        return
    _legacy_checked_profiles.add(profile_dir)
    found = legacy_copies.find(profile_dir)
    if not found or state.load().get("legacy_copies_declined"):
        return

    def measured(future: Future) -> None:
        if mw.col is None or paths.profile_dir() != profile_dir:
            return  # the profile changed meanwhile; ask next time it opens
        try:
            size_mb = future.result() / (1024 * 1024)
        except Exception:  # noqa: BLE001
            size_mb = 0.0
        if not askUser(
            "Older versions of the Kelma add-on kept hidden copies of this "
            f"collection in the profile folder ({size_mb:,.0f} MB). They are no "
            "longer used.\n\nDelete them? Your collection and media are not affected.",
            parent=mw,
            title="Kelma",
        ):
            st = state.load()
            st["legacy_copies_declined"] = True
            state.save(st)
            tooltip("Kept the old copies (kelma_shadow_* in the profile folder).")
            return

        def deleted(done: Future) -> None:
            try:
                failed = done.result()
            except Exception as err:  # noqa: BLE001
                tooltip(f"Could not delete the old copies: {err}")
                return
            if failed:
                tooltip(f"Could not delete {len(failed)} old copy file(s) in the profile folder.")
            else:
                tooltip(f"Deleted the old copies ({size_mb:,.0f} MB freed).")

        mw.taskman.run_in_background(
            lambda: legacy_copies.delete(found), deleted, uses_collection=False
        )

    mw.taskman.run_in_background(
        lambda: legacy_copies.total_bytes(found), measured, uses_collection=False
    )


def setup() -> None:
    """Entry point, called once after the profile/collection is ready."""
    # Each step is independent so a failure in one doesn't break the others.
    # Most importantly, deck badges must survive even if the menu/hook setup
    # throws — otherwise a GUI regression hides the green sync indicators.
    steps = [
        ("account credential migration", config.migrate_account_config),
        ("menu", _build_menu),
        ("sync hook", _install_sync_hook),
        ("deck badges", deckbadges.setup),
        ("update check", updater.schedule_automatic_check),
    ]
    # KelmaSync profiles must never fall through to native AnkiWeb auto-sync;
    # every other profile is an AnkiWeb account and syncs natively.
    steps.insert(2, ("native AnkiWeb guard", _install_native_sync_guard))
    steps.insert(1, ("Kelma profile", _ensure_kelma_profile))
    steps.append(("profile tracking", _install_profile_tracking))
    steps.append(("Kelma daily limits", _install_kelma_queue_rules))
    steps.append(("FSRS-7 re-dating", _install_fsrs7_redate))
    steps.append(("Card prerequisites", _install_prerequisites))
    steps.append(("sync spinner", lambda: gui_hooks.top_toolbar_did_redraw.append(_keep_spinner_after_redraw)))
    steps.append(("old dual-sync copies", _install_legacy_copy_check))

    for label, fn in steps:
        try:
            fn()
        except Exception as err:  # noqa: BLE001
            import traceback
            print(f"Kelma setup error ({label}): {err}\n{traceback.format_exc()}")
