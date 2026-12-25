from __future__ import annotations

import webbrowser
from datetime import datetime
from pathlib import Path, PurePosixPath

from PySide6.QtCore import QFile, QSize, QTimer, Qt, Signal
from PySide6.QtGui import QIcon, QPixmap, QStandardItem, QStandardItemModel
from PySide6.QtUiTools import QUiLoader
from PySide6.QtWidgets import (
    QAbstractItemView,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QStyle,
    QTableView,
    QVBoxLayout,
    QWidget,
)

from plugin_api import (
    CommitFilesDialog,
    CommitHistoryEntry,
    FileChange,
    GitHubAuthError,
    GitOperationError,
    GitService,
    LocalConfigStore,
    MetadataStore,
    Project,
    Repo,
    RepoStatus,
    UkoreHubError,
    check_repo_access,
    confirm_action,
    format_commit_date,
    format_relative_time,
    open_in_file_explorer,
    show_exclusive,
    wrap_scrollable,
)
from plugins.core.submit.commit_dialog import CommitDialog
from plugins.core.submit.commit_log_worker import CommitLogWorker
from plugins.core.submit.conflict_dialog import ConflictResolutionDialog
from plugins.core.submit.git_stream_worker import GitStreamWorker
from plugins.core.submit.status_worker import RepoStatusWorker

# How long a "fresh" (clean + synced) notification state stays valid before
# the freshness timer reverts it to "loading" (hidden), pending the next
# refresh_status() call. Only the reassuring "fresh" state expires this way —
# a "dirty"/"behind" warning is left standing even if stale, since a false
# warning is safer than a false all-clear.
FRESHNESS_WINDOW_MS = 10 * 60 * 1000
# Background repoll of the commit history panel while the app just sits
# open on this tab — set_repo/refresh_status/push already trigger an
# immediate poll, this just catches teammates' pushes in between.
COMMIT_LOG_POLL_INTERVAL_MS = 60 * 1000
_NOTIFICATION_ICON_SIZE = 14
_UI_FILE = Path(__file__).resolve().parent / "submit_section.ui"
# Commit-history panels' merged Time column: relative ("3 days ago") inside
# this window, absolute date ("15 Jan 2024") beyond it.
_RELATIVE_TIME_CUTOFF_DAYS = 7
# Modified/Staged tables' Time column uses a tighter 1-day window — these are
# working-tree edits, so "today" is the boundary that actually matters, not a
# week.
_FILE_TIME_CUTOFF_DAYS = 1

# FileChange.change_type -> what the Modified column shows.
_CHANGE_TYPE_LABELS = {
    "untracked": "Added",
    "added": "Added",
    "modified": "Modified",
    "deleted": "Removed",
    "renamed": "Renamed",
}

# Roles used to stash the real repo-relative path (and raw change_type, for
# revert's untracked/tracked split) on a Modified/Staged row's File Name
# item, so display formatting/sorting never has to be reverse-parsed.
_PATH_ROLE = Qt.UserRole + 1
_CHANGE_TYPE_ROLE = Qt.UserRole + 2


def _format_relative_or_absolute(raw: str, cutoff_days: int) -> str:
    """format_relative_time ("3 days ago") within cutoff_days, otherwise
    format_commit_date ("15 Jan 2024") — shared by the commit-history
    panels' Time column (_format_commit_time, 7-day cutoff) and the
    Modified/Staged tables' Time column (_format_file_mtime, 1-day cutoff)."""
    if not raw:
        return raw
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return format_relative_time(raw)
    now = datetime.now(dt.tzinfo) if dt.tzinfo else datetime.now()
    if (now - dt).days < cutoff_days:
        return format_relative_time(raw)
    return format_commit_date(raw)


def _format_commit_time(raw: str) -> str:
    return _format_relative_or_absolute(raw, _RELATIVE_TIME_CUTOFF_DAYS)


def _format_file_mtime(mtime: float | None) -> str:
    """Modified/Staged tables' Time column — the file's on-disk last-modified
    time (working-tree changes aren't committed yet, so there's no commit
    timestamp to show instead). None (file already gone from disk, e.g. a
    staged delete) shows as "—"."""
    if mtime is None:
        return "—"
    raw = datetime.fromtimestamp(mtime).isoformat()
    return _format_relative_or_absolute(raw, _FILE_TIME_CUTOFF_DAYS)


def _load_ui_form(parent: QWidget | None = None) -> QWidget:
    """Loads submit_section.ui at runtime (QUiLoader, no compile step) so a
    Designer edit to that file takes effect on the next app launch without
    rebuilding anything. Only stock Qt widget classes are used in the .ui,
    so no promoted-widget registration is needed."""
    loader = QUiLoader()
    ui_file = QFile(str(_UI_FILE))
    ui_file.open(QFile.ReadOnly)
    try:
        form = loader.load(ui_file, parent)
    finally:
        ui_file.close()
    return form


class RepoGitStatusPage(QWidget):
    sync_started = Signal()
    sync_finished = Signal()
    sync_failed = Signal(str)
    browse_file_requested = Signal(Path)

    def __init__(self, parent=None, *, store: MetadataStore, local_config_store: LocalConfigStore, git_service: GitService):
        super().__init__(parent)
        self.store = store
        self.local_config_store = local_config_store
        self.git_service = git_service

        self._project: Project | None = None
        self._repo: Repo | None = None
        self._workspace_root: str | None = None
        self._git_worker: GitStreamWorker | None = None
        self._status_worker: RepoStatusWorker | None = None
        self._stream_worker: GitStreamWorker | None = None
        self._stage_worker: GitStreamWorker | None = None
        self._unstage_worker: GitStreamWorker | None = None
        self._revert_worker: GitStreamWorker | None = None
        self._repair_worker: GitStreamWorker | None = None
        self._diagnostics_worker: GitStreamWorker | None = None
        self._commit_log_worker: CommitLogWorker | None = None
        self._commit_log_entries: dict[str, list[CommitHistoryEntry]] = {"local": [], "new": []}
        self._commit_log_avatar_cache: dict[str, bytes | None] = {}
        self._commit_files_dialog: CommitFilesDialog | None = None
        self._last_status: RepoStatus | None = None
        # Set from _on_commit_log_ready (the "Sync New Commit" list) —
        # combined with _last_status.is_clean in _update_notification to pick
        # the notification row's state.
        self._has_new_commits = False
        # Re-entrancy guard for _on_table_selected: clearSelection() on the
        # other table fires its own selectionChanged, which would otherwise
        # bounce back and forth between the two tables.
        self._suppress_selection_sync = False
        # Counts in-flight refresh/sync workers so the progressBar (added to
        # submit_section.ui) only ever goes idle once every last one of them
        # has actually finished — see _busy_begin/_busy_end.
        self._busy_count = 0

        # listWidget_notification row (NotificationRegistry — see plugin.py's
        # api.register_notification call) — replaces the old sidebar-row
        # status dot (SectionSpec.trailing_widget_factory). This page
        # owns/updates it directly via _set_notification_state, driven by
        # _update_notification (called from _on_status_ready and
        # _on_commit_log_ready, the two things this combines).
        # _freshness_timer flips a "fresh" (clean + synced, just-verified)
        # state back to "loading" (hidden) once that verification is more
        # than FRESHNESS_WINDOW_MS old; every call to refresh_status()
        # restarts it. Deliberately independent of tableView_git_status's
        # diagnostics (auth/clone/up-to-date) — this only ever reflects
        # working-tree cleanliness + whether "Sync New Commit" has anything
        # pending.
        self.notification_widget = QWidget()
        notification_layout = QHBoxLayout(self.notification_widget)
        notification_layout.setContentsMargins(6, 4, 6, 4)
        notification_layout.setSpacing(6)
        self._notification_icon = QLabel()
        self._notification_icon.setFixedSize(_NOTIFICATION_ICON_SIZE, _NOTIFICATION_ICON_SIZE)
        self._notification_text = QLabel()
        notification_layout.addWidget(self._notification_icon)
        notification_layout.addWidget(self._notification_text, 1)
        self._freshness_timer = QTimer(self)
        self._freshness_timer.setSingleShot(True)
        self._freshness_timer.timeout.connect(lambda: self._set_notification_state("loading"))
        self._set_notification_state("loading")

        self.empty_label = QLabel("Select a repo to see this information.")

        self._ui = _load_ui_form()
        self._setup_ui_widgets()

        # Without this scroll wrapper, a window-height squeeze can shrink a
        # whole group box (border and title included) to 0 height instead of
        # just showing fewer rows — see the "Card->table rewrite" note this
        # plugin's doc keeps. Same wrap_scrollable(page content) shape as
        # project_editor/custom_paths_settings_page.py and friends.
        scroll = wrap_scrollable(self._ui)
        self.content_widget = QWidget()
        content_wrap_layout = QVBoxLayout(self.content_widget)
        content_wrap_layout.setContentsMargins(0, 0, 0, 0)
        content_wrap_layout.addWidget(scroll)

        layout = QVBoxLayout(self)
        layout.addWidget(self.empty_label)
        layout.addWidget(self.content_widget)
        self.content_widget.setVisible(False)

        self._commit_log_timer = QTimer(self)
        self._commit_log_timer.setInterval(COMMIT_LOG_POLL_INTERVAL_MS)
        self._commit_log_timer.timeout.connect(self._poll_commit_log)
        self._commit_log_timer.start()

        # sync_started/finished/failed already bracket the whole Sync New
        # Commit flow (access-check sub-step included — see start_sync), so
        # the progress bar's busy state can just ride those instead of
        # tracking _git_worker directly.
        self.sync_started.connect(lambda: self._busy_begin("Syncing..."))
        self.sync_finished.connect(self._busy_end)
        self.sync_failed.connect(lambda _message: self._busy_end())

    # -- .ui wiring -----------------------------------------------------

    def _setup_ui_widgets(self) -> None:
        find = self._ui.findChild
        self.sync_button: QPushButton = find(QPushButton, "pushButton_sync")
        self.refresh_button: QPushButton = find(QPushButton, "pushButton_refresh_status")
        self.repair_button: QPushButton = find(QPushButton, "pushButton_repair")
        self.repair_button.setVisible(False)
        self.plain_text_git_log: QPlainTextEdit = find(QPlainTextEdit, "plainTextEdit_git_log")
        self.plain_text_git_log.setMaximumBlockCount(5000)

        self.progress_bar: QProgressBar = find(QProgressBar, "progressBar")
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.setFormat("")

        self.table_git_status: QTableView = find(QTableView, "tableView_git_status")
        self.table_modified: QTableView = find(QTableView, "tableView_modified")
        self.table_staged: QTableView = find(QTableView, "tableView_staged")
        self.table_local_commit_history: QTableView = find(QTableView, "tableView_local_commit_history")
        self.table_new_commit_history: QTableView = find(QTableView, "tableView_new_commit_history")

        self.revert_button: QPushButton = find(QPushButton, "pushButton_revert")
        self.stage_button: QPushButton = find(QPushButton, "pushButton_stage")
        self.submit_all_staged_button: QPushButton = find(QPushButton, "pushButton_submit_all_staged")
        self.local_dir_button: QPushButton = find(QPushButton, "pushButton_local_dir")
        self.repo_website_button: QPushButton = find(QPushButton, "pushButton_repo_website")

        self.modified_model = QStandardItemModel(0, 4, self)
        self.modified_model.setHorizontalHeaderLabels(["File Name", "File Path", "Modified", "Time"])
        self.table_modified.setModel(self.modified_model)

        self.staged_model = QStandardItemModel(0, 4, self)
        self.staged_model.setHorizontalHeaderLabels(["File Name", "File Path", "Modified", "Time"])
        self.table_staged.setModel(self.staged_model)

        for table in (self.table_modified, self.table_staged):
            table.setSelectionBehavior(QAbstractItemView.SelectRows)
            table.setSelectionMode(QAbstractItemView.ExtendedSelection)
            table.setEditTriggers(QAbstractItemView.NoEditTriggers)
            table.verticalHeader().setVisible(False)
            table.setContextMenuPolicy(Qt.CustomContextMenu)
            table.customContextMenuRequested.connect(lambda pos, t=table: self._show_inspect_menu(t, pos))
            header = table.horizontalHeader()
            # Interactive (not ResizeToContents) so these start out wider
            # than their content and the user can still drag them further —
            # ResizeToContents would keep shrinking File Name/Modified back
            # down to fit whatever's currently in the table.
            header.setSectionResizeMode(0, QHeaderView.Interactive)
            header.setSectionResizeMode(1, QHeaderView.Stretch)
            header.setSectionResizeMode(2, QHeaderView.Interactive)
            header.setSectionResizeMode(3, QHeaderView.Interactive)
            table.setColumnWidth(0, 240)
            table.setColumnWidth(2, 110)
            table.setColumnWidth(3, 130)

        # Modified/Staged share one Stage/Unstage button (pushButton_stage),
        # so only one table's selection can be "live" at a time — selecting
        # rows in either table clears the other's, otherwise the click
        # handler couldn't tell which direction to act in.
        self.table_modified.selectionModel().selectionChanged.connect(
            lambda *_: self._on_table_selected(self.table_modified, self.table_staged)
        )
        self.table_staged.selectionModel().selectionChanged.connect(
            lambda *_: self._on_table_selected(self.table_staged, self.table_modified)
        )

        self.git_status_model = QStandardItemModel(0, 3, self)
        self.git_status_model.setHorizontalHeaderLabels(["Name", "Detail", "Status"])
        self.table_git_status.setModel(self.git_status_model)
        self.table_git_status.setSelectionMode(QAbstractItemView.NoSelection)
        self.table_git_status.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table_git_status.verticalHeader().setVisible(False)
        status_header = self.table_git_status.horizontalHeader()
        status_header.setSectionResizeMode(0, QHeaderView.ResizeToContents)
        status_header.setSectionResizeMode(1, QHeaderView.Stretch)
        status_header.setSectionResizeMode(2, QHeaderView.ResizeToContents)

        self.local_commit_log_model = self._setup_commit_log_table(self.table_local_commit_history, "local")
        self.new_commit_log_model = self._setup_commit_log_table(self.table_new_commit_history, "new")

        self.sync_button.clicked.connect(self.start_sync)
        self.refresh_button.clicked.connect(self.refresh_status)
        self.repair_button.clicked.connect(self._on_repair_clicked)
        self.stage_button.clicked.connect(self._on_stage_clicked)
        self.revert_button.clicked.connect(self._on_revert_clicked)
        self.submit_all_staged_button.clicked.connect(self._on_submit_all_staged_clicked)
        self.local_dir_button.clicked.connect(self._on_local_dir_clicked)
        self.repo_website_button.clicked.connect(self._on_repo_website_clicked)

    def _setup_commit_log_table(self, table: QTableView, entries_key: str) -> QStandardItemModel:
        """Shared setup for tableView_local_commit_history/
        tableView_new_commit_history — same 4-column layout and behavior,
        differing only in which half of self._commit_log_entries a
        double-click looks the row up in."""
        model = QStandardItemModel(0, 4, self)
        model.setHorizontalHeaderLabels(["", "Author", "Message", "Time"])
        table.setModel(model)
        table.setSelectionMode(QAbstractItemView.NoSelection)
        table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        table.verticalHeader().setVisible(False)
        table.setIconSize(QSize(20, 20))
        header = table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeToContents)
        header.setSectionResizeMode(2, QHeaderView.Stretch)
        table.doubleClicked.connect(lambda index, key=entries_key: self._on_commit_row_double_clicked(key, index))
        return model

    def set_repo(self, project: Project | None, repo: Repo | None, workspace_root: str | None) -> None:
        self._project = project
        self._repo = repo
        self._workspace_root = workspace_root
        self.repair_button.setVisible(False)
        if repo is None:
            self._freshness_timer.stop()
            self._set_notification_state("loading")
            show_exclusive(self.empty_label, self.content_widget)
            return
        show_exclusive(self.content_widget, self.empty_label)
        self.refresh_status()

    def _dest_path(self) -> Path:
        return Path(self._workspace_root) / self._repo.local_path

    def _append_log(self, text: str) -> None:
        self.plain_text_git_log.appendPlainText(text)
        scrollbar = self.plain_text_git_log.verticalScrollBar()
        scrollbar.setValue(scrollbar.maximum())

    # state: "loading" (hidden — a check is in flight/stale), "behind"
    # ("Sync New Commit" has entries), "dirty" (working tree not clean),
    # "fresh" (clean and synced). "behind" outranks "dirty" in
    # _update_notification since it needs a sync before anything else here
    # is meaningful.
    _NOTIFICATION_ICONS = {
        "behind": QStyle.SP_MessageBoxWarning,
        "dirty": QStyle.SP_MessageBoxWarning,
        "fresh": QStyle.SP_DialogApplyButton,
    }
    _NOTIFICATION_TEXT = {
        "behind": "New Commit Not Sync!",
        "dirty": "You have modified!",
        "fresh": "Up to date",
    }

    def _set_notification_state(self, state: str) -> None:
        if state == "loading":
            self.notification_widget.setVisible(False)
            return
        icon = self.style().standardIcon(self._NOTIFICATION_ICONS[state])
        text = self._NOTIFICATION_TEXT[state]
        self._notification_icon.setPixmap(icon.pixmap(_NOTIFICATION_ICON_SIZE, _NOTIFICATION_ICON_SIZE))
        self._notification_text.setText(text)
        self.notification_widget.setToolTip(text)
        self.notification_widget.setVisible(True)

    def _update_notification(self) -> None:
        """Combines the two things the notification row reports on —
        _last_status.is_clean (from _on_status_ready) and _has_new_commits
        (from _on_commit_log_ready) — called after either changes. Does
        nothing until at least one status check has actually come back, so
        the row stays hidden ("loading") rather than flashing a wrong
        default state."""
        if self._last_status is None:
            return
        if self._has_new_commits:
            self._set_notification_state("behind")
            self._freshness_timer.stop()
        elif not self._last_status.is_clean:
            self._set_notification_state("dirty")
            self._freshness_timer.stop()
        else:
            self._set_notification_state("fresh")
            self._freshness_timer.start(FRESHNESS_WINDOW_MS)

    def _busy_begin(self, label: str = "") -> None:
        self._busy_count += 1
        if self._busy_count == 1:
            self.progress_bar.setRange(0, 0)  # indeterminate/marquee — no known duration for any git op here
            self.progress_bar.setFormat(label)

    def _busy_end(self) -> None:
        self._busy_count = max(0, self._busy_count - 1)
        if self._busy_count == 0:
            self.progress_bar.setRange(0, 100)
            self.progress_bar.setValue(0)
            self.progress_bar.setFormat("")

    # -- status (Modified / Staged tables + diagnostics) -----------------

    def refresh_status(self) -> None:
        if self._repo is None or self._workspace_root is None:
            return
        # Every refresh (Sync, Refresh Status, repo switch — the only
        # triggers the notification row reacts to) starts out "loading"
        # (hidden) until the new checks report back, so the row never shows
        # a stale/wrong-repo state while a fresh one is in flight.
        self._freshness_timer.stop()
        self._set_notification_state("loading")
        dest_path = self._dest_path()
        if not (dest_path / ".git").exists():
            self.modified_model.removeRows(0, self.modified_model.rowCount())
            self.staged_model.removeRows(0, self.staged_model.rowCount())
            return
        self._poll_commit_log()
        self._run_diagnostics()
        if self._status_worker is not None and self._status_worker.isRunning():
            # A previous refresh is still in flight (e.g. rapid clicks on
            # Refresh Status/tab switches) — don't orphan it mid-run, which
            # crashes the app when its QThread object gets garbage collected
            # while still alive. Just let the in-flight one finish.
            return
        self._status_worker = RepoStatusWorker(self.git_service, dest_path)
        self._status_worker.status_ready.connect(self._on_status_ready)
        self._status_worker.failed.connect(self._on_status_failed)
        self._status_worker.finished.connect(self._busy_end)
        self._busy_begin("Refreshing...")
        self._status_worker.start()

    def _on_status_ready(self, status: RepoStatus) -> None:
        self._last_status = status
        self.repair_button.setVisible(False)
        self._populate_file_table(self.modified_model, status.unstaged_changes)
        self._populate_file_table(self.staged_model, status.staged_changes)
        self._update_notification()

    def _on_status_failed(self, message: str) -> None:
        self._append_log(f"--- Failed to read status: {message} ---")
        if self.git_service.is_index_corrupt_error(message):
            self._last_status = None
            self.modified_model.removeRows(0, self.modified_model.rowCount())
            self.staged_model.removeRows(0, self.staged_model.rowCount())
            self.repair_button.setVisible(True)
            self._append_log("--- This repo's git index is corrupt. Click 'Repair Repo' to fix it. ---")

    def _on_repair_clicked(self) -> None:
        if self._repo is None or self._workspace_root is None:
            return
        dest_path = self._dest_path()
        confirmed = confirm_action(
            self,
            "Repair Repo",
            f"Rebuild the git index of '{self._repo.name}'?\n\n"
            "Your files are not modified, but anything you had staged will need to be staged again.",
        )
        if not confirmed:
            return
        writers = (
            self._git_worker,
            self._stream_worker,
            self._stage_worker,
            self._unstage_worker,
            self._revert_worker,
            self._repair_worker,
        )
        if any(worker is not None and worker.isRunning() for worker in writers):
            QMessageBox.information(self, "Repair Repo", "Another git operation is still running. Try again shortly.")
            return
        self._set_repair_running(True)
        self._append_log("--- Repairing git index ---")
        self._repair_worker = GitStreamWorker(
            lambda on_output: self.git_service.repair_index(dest_path, on_output=on_output)
        )
        self._repair_worker.output.connect(self._append_log)
        self._repair_worker.finished_ok.connect(self._on_repair_finished)
        self._repair_worker.failed.connect(self._on_repair_failed)
        self._repair_worker.start()

    def _set_repair_running(self, running: bool) -> None:
        for button in (
            self.repair_button,
            self.sync_button,
            self.stage_button,
            self.revert_button,
            self.submit_all_staged_button,
        ):
            button.setEnabled(not running)
        if running:
            self._busy_begin("Repairing...")
        else:
            self._busy_end()

    def _on_repair_finished(self, backup_path: Path | None) -> None:
        self._set_repair_running(False)
        if backup_path is None:
            self._append_log("--- Git index is already readable, nothing to repair ---")
        else:
            self._append_log(f"--- Repair done (corrupt index kept at {backup_path}) ---")
        self.refresh_status()

    def _on_repair_failed(self, message: str) -> None:
        self._set_repair_running(False)
        self._append_log(f"--- Repair failed: {message} ---")
        QMessageBox.warning(self, "Repair Failed", message)

    def _populate_file_table(self, model: QStandardItemModel, changes: list[FileChange]) -> None:
        model.removeRows(0, model.rowCount())
        dest_path = self._dest_path()
        rows: list[tuple[FileChange, float | None]] = []
        for change in changes:
            try:
                mtime = (dest_path / change.path).stat().st_mtime
            except OSError:
                # Gone from disk already (e.g. a staged delete) — no
                # filesystem timestamp to show.
                mtime = None
            rows.append((change, mtime))
        # Latest-modified first by default; files with no mtime sort last
        # instead of floating to the top ahead of everything real.
        rows.sort(key=lambda row: (row[1] is None, -row[1] if row[1] is not None else 0, row[0].path))
        for change, mtime in rows:
            pure_path = PurePosixPath(change.path)
            name_item = QStandardItem(pure_path.name)
            name_item.setData(change.path, _PATH_ROLE)
            name_item.setData(change.change_type, _CHANGE_TYPE_ROLE)
            parent = str(pure_path.parent)
            path_item = QStandardItem("" if parent == "." else parent)
            type_item = QStandardItem(_CHANGE_TYPE_LABELS.get(change.change_type, change.change_type.title()))
            time_item = QStandardItem(_format_file_mtime(mtime))
            model.appendRow([name_item, path_item, type_item, time_item])

    def _selected_rows_data(self, table: QTableView, model: QStandardItemModel) -> list[tuple[str, str]]:
        rows = {index.row() for index in table.selectionModel().selectedRows()}
        return [
            (model.item(row, 0).data(_PATH_ROLE), model.item(row, 0).data(_CHANGE_TYPE_ROLE)) for row in sorted(rows)
        ]

    def _show_inspect_menu(self, table: QTableView, pos) -> None:
        index = table.indexAt(pos)
        if not index.isValid() or self._repo is None:
            return
        path = table.model().item(index.row(), 0).data(_PATH_ROLE)
        menu = QMenu(self)
        inspect_action = menu.addAction("Inspect in Explorer")
        action = menu.exec(table.viewport().mapToGlobal(pos))
        if action == inspect_action:
            self.browse_file_requested.emit(self._dest_path() / path)

    # -- diagnostics table (Token & Auth / Clone / Up-to-date) ------------

    def _run_diagnostics(self) -> None:
        if self._repo is None:
            return
        if self._diagnostics_worker is not None and self._diagnostics_worker.isRunning():
            # Same "don't orphan an in-flight worker" guard every other
            # worker on this page uses.
            return
        repo = self._repo
        dest_path = self._dest_path()
        git_service = self.git_service

        def action(_on_output):
            results: list[tuple[str, str, bool]] = []

            token = git_service.get_github_token()
            owner_repo = git_service.parse_github_owner_repo(repo.git_url)
            if token is None:
                results.append(("Token & Auth", "No GitHub token found — please log in.", False))
            elif owner_repo is not None:
                try:
                    has_access = check_repo_access(owner_repo[0], owner_repo[1], token)
                    detail = (
                        "Authenticated, repo access confirmed."
                        if has_access
                        else f"No access to {owner_repo[0]}/{owner_repo[1]}."
                    )
                    results.append(("Token & Auth", detail, has_access))
                except GitHubAuthError as exc:
                    results.append(("Token & Auth", str(exc), False))
            else:
                results.append(("Token & Auth", "Token present (non-GitHub remote, access not checked).", True))

            is_cloned = git_service.is_cloned(dest_path)
            results.append(
                ("Clone", "Repo cloned and .git present." if is_cloned else "Repo not cloned locally.", is_cloned)
            )

            if is_cloned:
                try:
                    git_service.fetch(dest_path)
                except GitOperationError:
                    pass  # offline/auth hiccup — fall back to whatever's already local
                ahead_behind = git_service.get_ahead_behind(dest_path)
                if ahead_behind is None:
                    results.append(("Up-to-date", "No upstream branch configured.", False))
                else:
                    ahead, behind = ahead_behind
                    if behind > 0:
                        results.append(("Up-to-date", f"{behind} commit(s) behind origin — sync to update.", False))
                    else:
                        detail = (
                            "Up to date."
                            if ahead == 0
                            else f"Up to date locally, {ahead} commit(s) ahead (not yet pushed)."
                        )
                        results.append(("Up-to-date", detail, True))
            else:
                results.append(("Up-to-date", "Not cloned yet.", False))

            return results

        self._diagnostics_worker = GitStreamWorker(action)
        self._diagnostics_worker.finished_ok.connect(self._on_diagnostics_ready)
        self._diagnostics_worker.failed.connect(
            lambda message: self._append_log(f"--- Diagnostics check failed: {message} ---")
        )
        self._diagnostics_worker.finished.connect(self._busy_end)
        self._busy_begin("Refreshing...")
        self._diagnostics_worker.start()

    def _on_diagnostics_ready(self, results: list[tuple[str, str, bool]]) -> None:
        self.git_status_model.removeRows(0, self.git_status_model.rowCount())
        for name, detail, ok in results:
            name_item = QStandardItem(name)
            detail_item = QStandardItem(detail)
            status_item = QStandardItem()
            standard_icon = QStyle.SP_DialogApplyButton if ok else QStyle.SP_MessageBoxWarning
            status_item.setIcon(self.style().standardIcon(standard_icon))
            self.git_status_model.appendRow([name_item, detail_item, status_item])

    # -- commit history panel ------------------------------------------------

    def _poll_commit_log(self) -> None:
        if self._repo is None or self._workspace_root is None:
            return
        if self._commit_log_worker is not None and self._commit_log_worker.isRunning():
            # A previous poll is still in flight — don't orphan it mid-run
            # (same guard every other worker on this page uses); the next
            # trigger (timer/refresh/push) will pick up whatever changed.
            return
        dest_path = self._dest_path()
        if not self.git_service.is_cloned(dest_path):
            return
        self._commit_log_worker = CommitLogWorker(
            self.git_service, dest_path, self.git_service.get_github_token(), avatar_cache=self._commit_log_avatar_cache
        )
        self._commit_log_worker.entries_ready.connect(self._on_commit_log_ready)
        self._commit_log_worker.finished.connect(self._busy_end)
        self._busy_begin("Refreshing...")
        self._commit_log_worker.start()

    def _on_commit_log_ready(
        self, local_entries: list[CommitHistoryEntry], new_entries: list[CommitHistoryEntry]
    ) -> None:
        self._commit_log_entries["local"] = local_entries
        self._commit_log_entries["new"] = new_entries
        self._populate_commit_log_model(self.local_commit_log_model, local_entries)
        self._populate_commit_log_model(self.new_commit_log_model, new_entries)
        self._has_new_commits = bool(new_entries)
        self._update_notification()

    def _populate_commit_log_model(self, model: QStandardItemModel, entries: list[CommitHistoryEntry]) -> None:
        model.removeRows(0, model.rowCount())
        for entry in entries:
            avatar_item = QStandardItem()
            if entry.avatar_bytes:
                pixmap = QPixmap()
                pixmap.loadFromData(entry.avatar_bytes)
                avatar_item.setIcon(QIcon(pixmap))
            else:
                # No avatar (local-git only, no GitHub API call for this
                # panel) — same generic person glyph the previous
                # CommitCard-based panel fell back to.
                avatar_item.setText("\U0001F464")
                avatar_item.setTextAlignment(Qt.AlignCenter)
            model.appendRow(
                [
                    avatar_item,
                    QStandardItem(entry.author_display),
                    QStandardItem(entry.message),
                    QStandardItem(_format_commit_time(entry.date)),
                ]
            )

    def _on_commit_row_double_clicked(self, entries_key: str, index) -> None:
        entries = self._commit_log_entries[entries_key]
        row = index.row()
        if not (0 <= row < len(entries)):
            return
        # Non-modal, fresh dialog per double-click — replaces the previous
        # one (if a row was already open) rather than stacking windows.
        if self._commit_files_dialog is not None:
            self._commit_files_dialog.close()
        self._commit_files_dialog = CommitFilesDialog(
            self,
            git_service=self.git_service,
            repo_path=self._dest_path(),
            entry=entries[row],
            on_browse_file=self.browse_file_requested.emit,
        )
        # WA_DeleteOnClose destroys the underlying C++ object as soon as the
        # dialog is closed (including via the window's own X button), but
        # this Python attribute would otherwise keep pointing at it — the
        # next double-click's .close() call above would then raise on the
        # already-deleted object and never reach dialog creation.
        self._commit_files_dialog.finished.connect(self._on_commit_files_dialog_finished)
        self._commit_files_dialog.show()

    def _on_commit_files_dialog_finished(self) -> None:
        self._commit_files_dialog = None

    def _on_repo_website_clicked(self) -> None:
        if self._repo is None:
            return
        owner_repo = self.git_service.parse_github_owner_repo(self._repo.git_url)
        if owner_repo is None:
            QMessageBox.warning(self, "Repo Site", "This repo's remote isn't a github.com URL.")
            return
        owner, name = owner_repo
        webbrowser.open(f"https://github.com/{owner}/{name}")

    def _on_local_dir_clicked(self) -> None:
        if self._repo is None:
            return
        open_in_file_explorer(self._dest_path())

    # -- stage / unstage / revert (multi-selection) --------------------------

    def _on_table_selected(self, active_table: QTableView, other_table: QTableView) -> None:
        """Modified and Staged share one Stage/Unstage button, so at most one
        of them may have a selection at a time — otherwise _on_stage_clicked
        couldn't tell which direction to act in. Selecting rows in
        active_table clears other_table's selection; an empty selection
        (e.g. the user ctrl-clicked down to zero rows) is left alone since
        there's nothing to disambiguate."""
        if self._suppress_selection_sync:
            return
        if not active_table.selectionModel().selectedRows():
            return
        self._suppress_selection_sync = True
        try:
            other_table.clearSelection()
        finally:
            self._suppress_selection_sync = False

    def _on_stage_clicked(self) -> None:
        if self._repo is None:
            return
        modified_paths = [path for path, _ in self._selected_rows_data(self.table_modified, self.modified_model)]
        if modified_paths:
            self._start_stage(modified_paths)
            return
        staged_paths = [path for path, _ in self._selected_rows_data(self.table_staged, self.staged_model)]
        if staged_paths:
            self._start_unstage(staged_paths)

    def _start_stage(self, paths: list[str]) -> None:
        if self._stage_worker is not None and self._stage_worker.isRunning():
            # Same "don't orphan an in-flight worker" guard as start_sync /
            # refresh_status — a rapid second click would otherwise crash the
            # app when this QThread object gets garbage collected mid-run.
            return
        dest_path = self._dest_path()
        self.stage_button.setEnabled(False)
        self._stage_worker = GitStreamWorker(lambda on_output: self.git_service.stage_paths(dest_path, paths))
        self._stage_worker.finished_ok.connect(self._on_stage_finished)
        self._stage_worker.failed.connect(self._on_stage_failed)
        self._stage_worker.start()

    def _on_stage_finished(self, _result: object) -> None:
        self.stage_button.setEnabled(True)
        self.refresh_status()

    def _on_stage_failed(self, message: str) -> None:
        self.stage_button.setEnabled(True)
        QMessageBox.warning(self, "Stage Failed", message)

    def _start_unstage(self, paths: list[str]) -> None:
        if self._unstage_worker is not None and self._unstage_worker.isRunning():
            return
        dest_path = self._dest_path()
        self.stage_button.setEnabled(False)
        self._unstage_worker = GitStreamWorker(lambda on_output: self.git_service.unstage_paths(dest_path, paths))
        self._unstage_worker.finished_ok.connect(self._on_unstage_finished)
        self._unstage_worker.failed.connect(self._on_unstage_failed)
        self._unstage_worker.start()

    def _on_unstage_finished(self, _result: object) -> None:
        self.stage_button.setEnabled(True)
        self.refresh_status()

    def _on_unstage_failed(self, message: str) -> None:
        self.stage_button.setEnabled(True)
        QMessageBox.warning(self, "Restore Failed", message)

    def _on_revert_clicked(self) -> None:
        if self._repo is None:
            return
        selected = self._selected_rows_data(self.table_modified, self.modified_model)
        if not selected:
            return
        confirmed = confirm_action(
            self,
            "Revert",
            f"Revert {len(selected)} selected file(s)? This discards their changes and cannot be undone.",
        )
        if not confirmed:
            return
        if self._revert_worker is not None and self._revert_worker.isRunning():
            return
        untracked_paths = [path for path, change_type in selected if change_type == "untracked"]
        modified_paths = [path for path, change_type in selected if change_type != "untracked"]
        dest_path = self._dest_path()
        self.revert_button.setEnabled(False)
        self._revert_worker = GitStreamWorker(
            lambda on_output: self.git_service.revert_paths(
                dest_path, modified_paths=modified_paths, untracked_paths=untracked_paths
            )
        )
        self._revert_worker.finished_ok.connect(self._on_revert_finished)
        self._revert_worker.failed.connect(self._on_revert_failed)
        self._revert_worker.start()

    def _on_revert_finished(self, _result: object) -> None:
        self.revert_button.setEnabled(True)
        self.refresh_status()

    def _on_revert_failed(self, message: str) -> None:
        self.revert_button.setEnabled(True)
        QMessageBox.warning(self, "Revert Failed", message)

    # -- sync (clone/pull, unchanged) ----------------------------------------

    def start_sync(self) -> None:
        if self._repo is None or self._workspace_root is None:
            return
        if self._git_worker is not None and self._git_worker.isRunning():
            # A previous sync is still in flight (e.g. rapid clicks on
            # "Sync Others Commit") — don't orphan it mid-run, which crashes
            # the app when its QThread object gets garbage collected while
            # still alive. Just let the in-flight one finish (same guard
            # refresh_status() already has for _status_worker, below).
            return
        dest_path = self._dest_path()
        self.sync_button.setEnabled(False)
        self.sync_started.emit()

        if not self.git_service.is_cloned(dest_path):
            # Only relevant before the very first clone — once a repo is
            # cloned, ordinary pull/push failures already surface through
            # _on_sync_failed. Checking here means a private repo the
            # current GitHub account can't see gets a clear "contact your
            # admin" dialog up front instead of git's own opaque clone
            # error after it's already tried and failed.
            owner_repo = self.git_service.parse_github_owner_repo(self._repo.git_url)
            if owner_repo is not None:
                self._append_log(f"--- Checking access to '{self._repo.name}' ---")
                self._begin_access_check(owner_repo, dest_path)
                return
        self._begin_sync_worker(dest_path)

    def _begin_access_check(self, owner_repo: tuple[str, str], dest_path: Path) -> None:
        owner, name = owner_repo
        token = self.git_service.get_github_token()

        def action(_on_output):
            try:
                return check_repo_access(owner, name, token)
            except GitHubAuthError:
                # Can't verify (network hiccup, rate limit, ...) — don't
                # block the sync on an unrelated failure, just fall through
                # to the real clone attempt as before this check existed.
                return True

        self._git_worker = GitStreamWorker(action)
        self._git_worker.finished_ok.connect(
            lambda has_access: self._on_access_checked(has_access, owner, name, dest_path)
        )
        self._git_worker.failed.connect(self._on_sync_failed)
        self._git_worker.start()

    def _on_access_checked(self, has_access: bool, owner: str, name: str, dest_path: Path) -> None:
        if not has_access:
            self.sync_button.setEnabled(True)
            self._append_log(f"--- Access denied to '{owner}/{name}' ---")
            QMessageBox.warning(
                self,
                "Access Denied",
                f"Your GitHub account doesn't have access to '{owner}/{name}'.\n\n"
                "Please contact your admin to request access to this repository.",
            )
            self.sync_failed.emit(f"No access to {owner}/{name}")
            return
        self._begin_sync_worker(dest_path)

    def _begin_sync_worker(self, dest_path: Path) -> None:
        self._append_log(f"--- Syncing '{self._repo.name}' ---")
        self._git_worker = GitStreamWorker(
            lambda on_output: self.git_service.open_or_sync(self._repo.git_url, dest_path, on_output=on_output)
        )
        self._git_worker.output.connect(self._append_log)
        self._git_worker.finished_ok.connect(self._on_sync_finished)
        self._git_worker.failed.connect(self._on_sync_failed)
        self._git_worker.start()

    def _on_sync_finished(self, status: str) -> None:
        self.sync_button.setEnabled(True)
        try:
            self.store.mark_synced(self._project.id, self._repo.id, "cloned")
        except UkoreHubError:
            pass
        self._append_log(f"--- Done ({status}) ---")
        self.refresh_status()
        self.sync_finished.emit()

    def _on_sync_failed(self, message: str) -> None:
        dest_path = self._dest_path()
        if self.git_service.has_unresolved_merge(dest_path):
            # Sync's own pull (open_or_sync) can hit a real merge conflict
            # too, not just the Submit-workflow's pull step — same
            # per-file resolve dialog either way, then treat it as a
            # successful sync (there's no push step to chain into here,
            # unlike the commit workflow).
            if self._resolve_merge_conflict(dest_path):
                self._on_sync_finished("merged")
            else:
                self._mark_sync_error()
                self.refresh_status()
                self.sync_failed.emit("Merge not finished")
            return
        self._mark_sync_error()
        self._append_log(f"--- Failed: {message} ---")
        QMessageBox.warning(self, "Sync Failed", message)
        self.sync_failed.emit(message)

    def _mark_sync_error(self) -> None:
        self.sync_button.setEnabled(True)
        try:
            self.store.mark_status(self._project.id, self._repo.id, "error")
        except UkoreHubError:
            pass

    # -- commit -> pull -> (resolve conflicts) -> push -----------------------

    def _ensure_git_identity(self, dest_path) -> None:
        """A machine that has never had git.name/email set (a new artist's
        first-ever commit) fails the commit below with "Author identity
        unknown" instead of anything actionable. Checked right at the
        commit call itself, not just on app-start/repo-switch, so it still
        catches a repo that only just got cloned via Sync."""
        if self.git_service.has_user_identity(dest_path):
            return
        github_username = self.local_config_store.github_username
        if not github_username:
            return
        email = f"{github_username.lower().replace(' ', '_')}@users.noreply.github.com"
        self.git_service.set_user_identity(dest_path, github_username, email)

    def _on_submit_all_staged_clicked(self) -> None:
        if self._repo is None:
            return
        if self._git_worker is not None and self._git_worker.isRunning():
            # Sync's own pull is a merge in progress until git finishes it.
            QMessageBox.information(self, "Submit", "Sync is still running. Try again when it's done.")
            return
        dest_path = self._dest_path()
        # An unfinished merge is never an ordinary commit: whatever happens to
        # be staged would become the merge, and the rest of the teammates'
        # changes would be undone for everyone.
        if self.git_service.has_unresolved_merge(dest_path):
            if self._resolve_merge_conflict(dest_path):
                self._start_pull_step()
            else:
                self.refresh_status()
            return
        # Nothing staged doesn't mean nothing to do — a previous push can
        # have failed (e.g. an auth hiccup) after the commit already
        # succeeded locally, leaving commits sitting ahead of origin with no
        # staged files at all. Skip straight to pull -> push in that case
        # instead of opening CommitDialog only to fail on git's own "nothing
        # to commit", so Submit always finishes syncing whatever is pending.
        has_staged = bool(self._last_status and self._last_status.staged_changes)
        if has_staged:
            dialog = CommitDialog(self)
            if not dialog.exec():
                return
            message = dialog.message()
            amend = dialog.amend()

            self._ensure_git_identity(dest_path)
            try:
                self.git_service.commit(dest_path, message, amend=amend)
            except GitOperationError as exc:
                QMessageBox.warning(self, "Commit Failed", str(exc))
                return
            self._append_log("--- Committed ---")
        else:
            self._append_log("--- Nothing staged, pushing pending local commits ---")
        self._start_pull_step()

    def _set_workflow_running(self, running: bool) -> None:
        self.submit_all_staged_button.setEnabled(not running)
        self.stage_button.setEnabled(not running)

    def _start_pull_step(self) -> None:
        dest_path = self._dest_path()
        self._append_log("--- Pulling ---")
        self._set_workflow_running(True)
        self._stream_worker = GitStreamWorker(
            lambda on_output: self.git_service.pull(dest_path, on_output=on_output)
        )
        self._stream_worker.output.connect(self._append_log)
        self._stream_worker.finished_ok.connect(self._on_pull_step_finished)
        self._stream_worker.failed.connect(self._on_pull_step_failed)
        self._stream_worker.start()

    def _on_pull_step_finished(self) -> None:
        self._append_log("--- Pull done ---")
        self._start_push_step()

    def _on_pull_step_failed(self, message: str) -> None:
        dest_path = self._dest_path()
        if not self.git_service.has_unresolved_merge(dest_path):
            self._set_workflow_running(False)
            self._append_log(f"--- Pull failed: {message} ---")
            QMessageBox.warning(self, "Pull Failed", message)
            return
        if not self._resolve_merge_conflict(dest_path):
            self._set_workflow_running(False)
            self.refresh_status()
            return
        self._start_push_step()

    def _resolve_merge_conflict(self, dest_path: Path) -> bool:
        """Finishes the merge in progress: asks about each undecided file
        (ConflictResolutionDialog), then commits it with every incoming change
        in it. Shared by both pulls that can leave a conflict behind (Submit's
        and Sync's) and by Submit itself when an earlier merge was left
        unfinished. Returns True if the merge was completed. If not, it was
        either left as it is or, if the user chose to, cancelled."""
        self._append_log("--- Unfinished merge detected ---")
        try:
            conflicted = self.git_service.get_conflicted_files(dest_path)
        except GitOperationError as exc:
            QMessageBox.warning(self, "Merge Not Finished", str(exc))
            return False
        resolutions: dict[str, str] = {}
        if conflicted:
            dialog = ConflictResolutionDialog(
                self,
                git_service=self.git_service,
                repo_path=dest_path,
                github_token=self.git_service.get_github_token(),
                my_username=self.local_config_store.github_username,
                conflicted_files=conflicted,
            )
            accepted = bool(dialog.exec())
            resolutions = dialog.resolutions() if accepted else {}
        else:
            accepted = confirm_action(
                self,
                "Finish Merge",
                "A merge with your teammates' changes was started but not finished, and it has no conflicts left.\n\n"
                "Finish it now? All of their changes will be included.",
            )
        if not accepted:
            self._offer_merge_abort(dest_path)
            return False
        self._ensure_git_identity(dest_path)
        try:
            for file_path, keep in resolutions.items():
                self.git_service.resolve_conflict_file(dest_path, file_path, keep)
            edited = self.git_service.complete_merge(dest_path)
        except GitOperationError as exc:
            QMessageBox.warning(self, "Conflict Resolution Failed", str(exc))
            return False
        self._append_log("--- Conflicts resolved, merge completed ---")
        if edited:
            self._append_log(
                "--- These files have edits of yours on top of a teammate's version. "
                "Check them before staging: " + ", ".join(edited) + " ---"
            )
        return True

    def _offer_merge_abort(self, dest_path: Path) -> None:
        confirmed = confirm_action(
            self,
            "Cancel Merge",
            "The merge with your teammates' changes isn't finished, and you can't submit until it is.\n\n"
            "Cancel it and go back to how your files were before the sync? Your own commits are kept, "
            "and you can sync again later.\n\n"
            "Choose No to leave it as it is and finish it later with Submit or Sync.",
        )
        if not confirmed:
            self._append_log("--- Merge left unfinished: use Submit or Sync to continue it ---")
            return
        try:
            self.git_service.abort_merge(dest_path)
        except GitOperationError as exc:
            QMessageBox.warning(self, "Cancel Merge Failed", str(exc))
            return
        self._append_log("--- Merge cancelled, files are back to how they were before the sync ---")

    def _start_push_step(self) -> None:
        dest_path = self._dest_path()
        self._append_log("--- Pushing ---")
        self._stream_worker = GitStreamWorker(
            lambda on_output: self.git_service.push(dest_path, on_output=on_output)
        )
        self._stream_worker.output.connect(self._append_log)
        self._stream_worker.finished_ok.connect(self._on_push_finished)
        self._stream_worker.failed.connect(self._on_push_failed)
        self._stream_worker.start()

    def _on_push_finished(self) -> None:
        self._set_workflow_running(False)
        self._append_log("--- Push done ---")
        self.refresh_status()

    def _on_push_failed(self, message: str) -> None:
        self._set_workflow_running(False)
        self._append_log(f"--- Push failed: {message} ---")
        QMessageBox.warning(self, "Push Failed", message)
