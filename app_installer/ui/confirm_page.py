"""The Confirm and Blocked screens.

Everything in a Plan comes from an untrusted file, so it is only ever shown as
plain text. The Confirm screen writes back into name, launcher.name, icon_bytes,
icon_ext, program, register_mime, desktop_copy, keep_installed and
trash_old_launchers, and nothing else.
"""

from __future__ import annotations

import dataclasses
import logging
import os
import unicodedata
from pathlib import Path
from typing import Literal

from PySide6.QtCore import QBuffer, QByteArray, QIODevice, QSize, Qt, Signal
from PySide6.QtGui import QIcon, QImage, QImageReader, QPixmap
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QFileDialog, QFormLayout, QFrame, QHBoxLayout, QLabel,
    QLineEdit, QPushButton, QRadioButton, QScrollArea, QStyle, QVBoxLayout, QWidget,
)

from app_installer.desktop_entry import menu_name, visible_name
from app_installer.handlers.common import launcher_for_program
from app_installer.icon_render import (
    MAX_ICON_BYTES, OTHER_SUFFIXES, is_icon, is_svg, render_svg, usable_icon,
)
from app_installer.model import DesktopEntry, Notice, Plan, PlannedPath
from app_installer.paths import Paths
from app_installer.system import Runner, SubprocessRunner
from app_installer.ui.worker import JobRunner, Outcome

MAX_NAME = 200
_MAX_ICON_SIDE = 4096
_ICON_SIZE = 64
_PNG = b"\x89PNG\r\n\x1a\n"
_BIDI = frozenset("\u061c\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069")

SAFETY_NOTE = ("This tool installs apps but does not check whether they are safe. "
               "Only install software you trust.")
_KINDS = {"appimage": "AppImage", "archive": "Archive", "rpm": "RPM package"}
_ACTIONS = {"install": "Install", "repair": "Repair",
            "upgrade": "Upgrade", "downgrade": "Downgrade"}
_ROLES = {"program": "Program", "icon": "Icon", "launcher": "Launcher",
          "desktop_copy": "Desktop copy"}
_COMMAND_LINE = ("This looks like a command-line tool. A menu entry is of little use for it. "
                 "To use it, run it in a terminal: ")
_log = logging.getLogger(__name__)


def clean(text: object, limit: int = 2000) -> str:
    """One displayable line: no control, direction-override or undecodable characters."""
    line = "".join(
        "\ufffd" if c in _BIDI or unicodedata.category(c) in ("Cc", "Cs", "Zl", "Zp") else c
        for c in str(text)[:limit + 1]
    )
    return line if len(line) <= limit else line[:limit] + "…"


def clean_lines(text: object) -> str:
    """Text of several lines, such as what a package manager printed."""
    return "\n".join(clean(line.expandtabs(4)) for line in str(text).split("\n"))


def button_text(text: object) -> str:
    """Text for a button or a tick: "&" would mark a shortcut there."""
    return clean(text).replace("&", "&&")


def clean_name(text: str) -> str:
    """The name as it may be stored: trimmed and capped, without
    control characters and those that hide or reorder it."""
    kept = "".join(c for c in text if unicodedata.category(c) not in ("Cc", "Cs", "Zl", "Zp"))
    return visible_name(kept)[:MAX_NAME].strip()


def plain_label(text: str = "") -> QLabel:
    label = QLabel()
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setWordWrap(True)
    label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
    label.setText(text)
    return label


def read_icon_file(path: Path) -> tuple[bytes, Literal["png", "svg"] | None]:
    """Read an icon; raise ValueError with a one-line reason.

    None instead of a type means that usable_icon has to convert it first.
    """
    try:
        if not path.is_file():      # also keeps us from opening a FIFO
            raise ValueError("The icon must be a regular file.")
        with path.open("rb") as handle:
            data = handle.read(MAX_ICON_BYTES + 1)
    except OSError as error:
        raise ValueError("The icon file cannot be read.") from error
    if len(data) > MAX_ICON_BYTES:
        raise ValueError("The icon is larger than 5 MiB.")
    if data.startswith(_PNG):
        return data, "png"
    if is_svg(data):
        return data, "svg"
    if not is_icon(data):
        raise ValueError("The icon must be an image, such as PNG, SVG, ICO or JPEG.")
    return data, None


def _checked_icon(data: bytes, runner: Runner,
                  ) -> tuple[bytes, Literal["png", "svg"], bytes | None] | None:
    """A chosen icon as it will be installed, and an SVG's preview; None if unusable."""
    usable = usable_icon(data, runner)
    if usable is None:
        return None
    data, ext = usable
    preview = render_svg(data, runner) if ext == "svg" else None
    return None if ext == "svg" and preview is None else (data, ext, preview)


def render_icon(data: bytes | None, ext: str | None) -> QPixmap | None:
    """Untrusted PNG bytes at display size; None if they cannot be shown.

    SVG is never decoded here: icon_render.render_svg turns it into a PNG first.
    """
    image = decode_png(data) if ext == "png" else None
    return None if image is None else QPixmap.fromImage(image)


def decode_png(data: bytes | None) -> QImage | None:
    """The same without a QPixmap, so that it also works on a worker thread."""
    if not data or len(data) > MAX_ICON_BYTES:
        return None
    buffer = QBuffer()
    buffer.setData(QByteArray(data))
    buffer.open(QIODevice.OpenModeFlag.ReadOnly)
    # The format is fixed so the bytes cannot pick some other decoder.
    reader = QImageReader(buffer, QByteArray(b"png"))
    size = reader.size()
    if size.isValid():
        if max(size.width(), size.height()) > _MAX_ICON_SIDE:
            return None
        reader.setScaledSize(size.scaled(QSize(_ICON_SIZE, _ICON_SIZE),
                                         Qt.AspectRatioMode.KeepAspectRatio))
    else:
        reader.setScaledSize(QSize(_ICON_SIZE, _ICON_SIZE))
    image = reader.read()
    return None if image.isNull() else image


def scrolling(content: QWidget) -> QScrollArea:
    area = QScrollArea()
    area.setWidgetResizable(True)
    area.setFrameShape(QFrame.Shape.NoFrame)
    area.setWidget(content)
    return area


class ConfirmPage(QWidget):
    """Shows a Plan and writes the user's edits back into it."""

    cancel_requested = Signal()
    install_requested = Signal()

    def __init__(self, paths: Paths, parent: QWidget | None = None, *,
                 runner: Runner | None = None, jobs: JobRunner | None = None) -> None:
        super().__init__(parent)
        self._paths = paths
        self.plan: Plan | None = None
        self._runner = runner or SubprocessRunner()
        self._icon_jobs = jobs or JobRunner(self)    # checks a chosen SVG icon
        self._preview: bytes | None = None    # the PNG shown for an SVG icon
        self._checking = False    # a chosen icon is not yet known to be usable
        self._icon_chosen = False    # warnings about the earlier icon are then out of date
        self._choice = 0          # results of older checks are ignored
        self._installed_name = ""    # of the app that this file belongs to

        self.icon_label = QLabel()
        self.icon_label.setFixedSize(_ICON_SIZE, _ICON_SIZE)
        self.icon_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.change_button = QPushButton("Change…")
        self.change_button.clicked.connect(self._choose_icon)
        self.icon_error = plain_label()

        self.name_edit = QLineEdit()
        self.name_edit.setMaxLength(MAX_NAME)
        self.name_edit.setAcceptDrops(False)    # a dropped file is for the window
        self.name_edit.textChanged.connect(self._name_changed)

        self.menu_name_label = plain_label()    # a translated name from the file
        self.version_label = plain_label()
        self.replaces_label = plain_label()
        self.type_label = plain_label()
        self.source_label = plain_label()
        self.hash_label = plain_label()
        self.program_box = QComboBox()
        self.program_box.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.program_box.currentIndexChanged.connect(self._program_changed)

        # Only for an AppImage that was changed after it was installed.
        self.keep_panel = QFrame()
        self.keep_radio = QRadioButton()
        self.replace_radio = QRadioButton()
        keep_layout = QVBoxLayout(self.keep_panel)
        keep_layout.setContentsMargins(0, 0, 0, 0)
        keep_layout.addWidget(self.keep_radio)
        keep_layout.addWidget(self.replace_radio)
        self.keep_radio.toggled.connect(self._keep_toggled)

        self.paths_label = plain_label()
        self.exec_label = plain_label()

        self.register_check = QCheckBox("Register file types and links")
        self.register_check.toggled.connect(self._register_toggled)
        self.mime_label = plain_label()
        self.desktop_check = QCheckBox("Also put a launcher on the Desktop")
        if paths.desktop is None:
            self.desktop_check.setText(
                "No launcher on the Desktop: your settings name no Desktop folder that can be used")
            self.desktop_check.setEnabled(False)
        self.desktop_check.toggled.connect(self._desktop_toggled)

        # Launchers that this app did not write, and that look like the same app.
        self.old_panel = QFrame()
        self.old_label = plain_label()
        self.old_check = QCheckBox()
        self.old_check.toggled.connect(self._old_toggled)
        old_layout = QVBoxLayout(self.old_panel)
        old_layout.setContentsMargins(0, 0, 0, 0)
        old_layout.addWidget(self.old_label)
        old_layout.addWidget(self.old_check)

        self.warnings_panel = QFrame()
        self.warnings_panel.setObjectName("warnings")
        self.warnings_panel.setStyleSheet(
            "QFrame#warnings { background: #fff3cd; border: 1px solid #d39e00; }"
            "QFrame#warnings QLabel { color: #533f03; }")
        self.warnings_label = plain_label()
        QVBoxLayout(self.warnings_panel).addWidget(self.warnings_label)

        self.cancel_button = QPushButton("Cancel")
        self.cancel_button.clicked.connect(self.cancel_requested)
        self.action_button = QPushButton("Install")
        self.action_button.clicked.connect(self.install_requested)

        content = QWidget()
        body = QVBoxLayout(content)
        # First, as the lists below can be so long that nobody would scroll to it.
        body.addWidget(self.warnings_panel)
        icon_row = QHBoxLayout()
        icon_row.addWidget(self.icon_label)
        icon_row.addWidget(self.change_button)
        icon_row.addWidget(self.icon_error, 1)
        body.addLayout(icon_row)
        self.form = QFormLayout()
        # KDE's style would keep the fields at their size hint, which cuts off the source.
        self.form.setFieldGrowthPolicy(
            QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        self.form.addRow("Name", self.name_edit)
        self.form.addRow("", self.menu_name_label)
        self.form.addRow("Version", self.version_label)
        self.form.addRow("Replaces", self.replaces_label)
        self.form.addRow("Type", self.type_label)
        self.form.addRow("Source", self.source_label)
        self.form.addRow("SHA-256", self.hash_label)
        self.form.addRow("Program", self.program_box)
        body.addLayout(self.form)
        body.addWidget(self.keep_panel)
        body.addWidget(QLabel("What will happen"))
        body.addWidget(self.paths_label)
        body.addWidget(self.exec_label)
        body.addWidget(self.register_check)
        body.addWidget(self.mime_label)
        body.addWidget(self.desktop_check)
        body.addWidget(self.old_panel)
        body.addStretch()

        buttons = QHBoxLayout()
        buttons.addStretch()
        buttons.addWidget(self.cancel_button)
        buttons.addWidget(self.action_button)
        layout = QVBoxLayout(self)
        self.scroll_area = scrolling(content)
        layout.addWidget(self.scroll_area, 1)
        layout.addWidget(plain_label(SAFETY_NOTE))
        layout.addLayout(buttons)

    def load(self, plan: Plan, preview: bytes | None = None, installed_name: str = "") -> None:
        """Show plan; preview is the rendered PNG of an SVG icon, and installed_name
        that of the app which the file belongs to, if it is installed."""
        self.plan = None    # no write-back while the widgets are being filled
        self._choice += 1
        self._checking = False
        self._icon_chosen = False
        self._preview = preview
        self.change_button.setEnabled(not self._icon_jobs.busy)
        self.icon_error.clear()
        self.name_edit.setText(clean_name(plan.name))
        self.name_edit.setCursorPosition(0)

        self._installed_name = installed_name
        version = _version(plan.version)
        if plan.mode != "install":
            version += f" (installed: {_version(plan.existing_version)})"
        self.version_label.setText(version)
        self.keep_panel.setVisible(plan.keep_installed is not None)
        self.keep_radio.setText(button_text(
            f"Keep the installed program ({_version(plan.existing_version)})"))
        self.replace_radio.setText(button_text(
            f"Put in the version from this file ({_version(plan.version)})"))
        (self.replace_radio if plan.keep_installed is False else self.keep_radio).setChecked(True)
        self.type_label.setText(_KINDS.get(plan.kind, clean(plan.kind)))
        self.source_label.setText(clean(plan.source))
        self.hash_label.setText(clean(plan.source_sha256[:12], 12))

        self._fill_programs(plan)
        self.register_check.setChecked(plan.register_mime)
        if self._paths.desktop is None:
            plan.desktop_copy = False
        self.desktop_check.setChecked(plan.desktop_copy)
        old = plan.old_launchers
        self.old_panel.setVisible(bool(old))
        self.old_label.setText("This looks like the same app:\n" + "\n".join(map(clean, old)))
        self.old_check.setText(
            f"Move the old launcher{'s' if len(old) > 1 else ''} to the trash "
            "(otherwise both menu entries remain)")
        self.old_check.setChecked(plan.trash_old_launchers)

        self.plan = plan
        self._name_changed(self.name_edit.text())
        self._show_icon()
        self.scroll_area.verticalScrollBar().setValue(0)    # not where the last file was left

    def set_icon_file(self, path: Path) -> None:
        """Use the image at path as the icon, or say why it cannot be used.

        Anything but a PNG is first checked on a worker; until then nothing can be installed.
        """
        if self.plan is None or self._icon_jobs.busy:
            return
        try:
            data, ext = read_icon_file(path)
        except ValueError as error:
            self.icon_error.setText(str(error))
            return
        if ext == "png" and decode_png(data) is None:
            self.icon_error.setText("This PNG image is damaged or too large to be used as an icon.")
            return
        self._choice += 1
        if ext == "png":
            self._use_icon(data, ext, None)
            return
        choice, runner = self._choice, self._runner

        def done(outcome: Outcome) -> None:
            self.change_button.setEnabled(True)
            if outcome.error is not None:
                _log.error("checking the icon %s failed\n%s", path, outcome.traceback)
            if choice != self._choice:
                return
            if outcome.result is not None:
                self._use_icon(*outcome.result)
                return
            self._checking = False
            self.icon_error.setText(
                "This SVG icon cannot be rendered safely." if ext == "svg"
                else "This file is not an image that can be used as an icon.")
            self._refresh()

        self._checking = True
        self.change_button.setEnabled(False)
        self.icon_error.setText("Checking the icon…")
        self._icon_jobs.start(lambda progress: _checked_icon(data, runner), done)
        self._refresh()

    def _use_icon(self, data: bytes, ext: Literal["png", "svg"],
                  preview: bytes | None) -> None:
        assert self.plan is not None
        self._checking = False
        self._icon_chosen = True
        self._preview = preview
        self.icon_error.clear()
        self.plan.icon_bytes, self.plan.icon_ext = data, ext
        self._show_icon()
        self._refresh()

    @property
    def ready(self) -> bool:
        return self.action_button.isEnabled()

    def _choose_icon(self) -> None:
        kinds = " ".join(f"*{suffix}" for suffix in (".png", ".svg", *OTHER_SUFFIXES))
        chosen, _ = QFileDialog.getOpenFileName(self, "Choose an icon", "",
                                                f"Images ({kinds})")
        if chosen:
            self.set_icon_file(Path(chosen))

    def _show_icon(self) -> None:
        assert self.plan is not None
        if self.plan.icon_ext == "svg":
            pixmap = render_icon(self._preview, "png")
        else:
            pixmap = render_icon(self.plan.icon_bytes, self.plan.icon_ext)
        if pixmap is None:
            fallback = self.style().standardIcon(QStyle.StandardPixmap.SP_FileIcon)
            pixmap = QIcon.fromTheme("application-x-executable", fallback).pixmap(
                _ICON_SIZE, _ICON_SIZE)
        self.icon_label.setPixmap(pixmap)

    def _fill_programs(self, plan: Plan) -> None:
        self.program_box.clear()
        if plan.program is None:
            self.program_box.addItem("Choose a program…", None)
        choices = [c.rel_path for c in plan.candidates]
        if plan.program is not None and plan.program not in choices:
            choices.insert(0, plan.program)
        for rel_path in choices:
            self.program_box.addItem(clean(rel_path), rel_path)
        current = 0 if plan.program is None else choices.index(plan.program)
        self.program_box.setCurrentIndex(current)
        self.form.setRowVisible(self.program_box, plan.kind == "archive")

    def _name_changed(self, text: str) -> None:
        if self.plan is None:
            return
        name = clean_name(text)
        if name:
            self.plan.name = name
            if self.plan.launcher is not None:
                self.plan.launcher.name = name
        self._refresh()

    def _program_changed(self, index: int) -> None:
        if self.plan is not None and self.plan.kind == "archive":
            self.plan.program = self.program_box.itemData(index)
            self._refresh()

    def _register_toggled(self, checked: bool) -> None:
        if self.plan is not None:
            self.plan.register_mime = checked

    def _desktop_toggled(self, checked: bool) -> None:
        if self.plan is not None:
            self.plan.desktop_copy = checked
            self._refresh()

    def _old_toggled(self, checked: bool) -> None:
        if self.plan is not None:
            self.plan.trash_old_launchers = checked

    def _keep_toggled(self, checked: bool) -> None:
        if self.plan is not None and self.plan.keep_installed is not None:
            self.plan.keep_installed = checked
            self._refresh()

    # What install will really do with the current choices. Display only.

    def _action(self) -> str:
        """The label of the action button, unless an unmanaged item is replaced."""
        plan = self.plan
        assert plan is not None
        if plan.keep_installed:
            return _ACTIONS["repair"]    # only the launcher and the icon are written
        replaces = plan.mode in ("upgrade", "downgrade") or plan.keep_installed is False
        if replaces and (plan.version is None or plan.existing_version is None):
            return "Replace"
        return _ACTIONS[plan.mode]

    def _replaces(self) -> str:
        """The installed app and version that will go, if any."""
        plan = self.plan
        assert plan is not None
        if plan.keep_installed or (plan.mode not in ("upgrade", "downgrade")
                                   and plan.keep_installed is None):
            return ""
        version = (clean(plan.existing_version, 100) if plan.existing_version
                   else "(unknown version)")
        return f"{clean(self._installed_name or plan.original_name, MAX_NAME)} {version}"

    def _menu_name(self) -> str:
        """The name in the menu, if it is not the one in the name field."""
        plan = self.plan
        assert plan is not None
        # A name that the user has edited replaces the translated ones.
        if plan.launcher is None or plan.name != plan.original_name:
            return ""
        shown = menu_name(plan.name, plan.launcher.translations, os.environ)
        return "" if shown == plan.name else shown

    def _program_path(self) -> Path | None:
        plan = self.plan
        assert plan is not None
        planned = next((p.path for p in plan.paths if p.role == "program"), None)
        if plan.kind == "archive":
            if planned is None or plan.program is None:
                return None
            return planned / plan.program
        if planned is None and plan.launcher is not None:
            return plan.launcher.program
        return planned

    def _launcher(self) -> DesktopEntry | None:
        """The launcher for the program chosen now: its arguments and file types."""
        plan = self.plan
        assert plan is not None
        return None if plan.launcher is None else launcher_for_program(plan)

    def _hidden_notices(self) -> set[str]:
        """Codes of warnings that no longer apply to the current choices."""
        plan = self.plan
        assert plan is not None
        hidden = {"bad-icon", "bad-chosen-icon"} if self._icon_chosen else set()
        if "_launcher_program" in plan.extra:
            owner = plan.extra["_launcher_program"]
            if owner is None or plan.program != owner:    # the arguments are dropped
                hidden.add("no-sandbox-flag")
        return hidden

    def _warning(self, notice: Notice) -> str:
        program = self._program_path()
        if notice.code == "command-line-tool" and program is not None:
            return _COMMAND_LINE + clean(program)    # follows the chosen program
        return clean(notice.message)

    def _mime_types(self) -> list[str]:
        plan = self.plan
        assert plan is not None
        launcher = self._launcher()
        # Only with this key do the file types depend on the chosen program.
        if launcher is None or "_launcher_program" not in plan.extra:
            return plan.mime_types
        return launcher.mime_types

    def _icon_path(self) -> Path | None:
        plan = self.plan
        assert plan is not None
        if plan.icon_bytes is None or plan.icon_ext is None:
            return None
        return self._paths.icons / f"{plan.app_id}.{plan.icon_ext}"

    def effective_paths(self) -> list[PlannedPath]:
        """What install will really create, given the current choices."""
        plan = self.plan
        assert plan is not None
        shown: list[PlannedPath] = []
        icon = self._icon_path()
        for planned in plan.paths:
            if planned.role == "desktop_copy" and not plan.desktop_copy:
                continue
            if planned.role != "icon":
                shown.append(planned)
        if icon is not None:
            # "Replaces" was established for the planned path only.
            replaces = any(p.role == "icon" and p.path == icon and p.replaces_unmanaged
                           for p in plan.paths)
            shown.insert(min(1, len(shown)), PlannedPath(icon, "file", "icon", replaces))
        return shown

    def _exec_text(self) -> tuple[str, bool]:
        """The Exec line to show, and False if it cannot be built at all."""
        plan = self.plan
        assert plan is not None
        launcher = self._launcher()
        if launcher is None:
            return "", True
        program = self._program_path()
        if program is None:
            return "Choose a program to see the launcher's Exec line.", True
        try:
            from app_installer.desktop_entry import exec_line

            entry = dataclasses.replace(launcher, program=program,
                                        icon=self._icon_path())
            return clean(exec_line(entry), 20000), True
        except ValueError as error:
            return f"The launcher cannot be written: {clean(error)}", False

    def _refresh(self) -> None:
        plan = self.plan
        assert plan is not None
        paths = self.effective_paths()
        kept = " (kept as it is)" if plan.keep_installed else ""
        self.paths_label.setText("\n".join(
            f"{_ROLES[p.role]}: {clean(p.path)}" + ("/ (folder)" if p.type == "dir" else "")
            + (kept if p.role == "program" else "")
            for p in paths))
        in_menu = self._menu_name()
        self.menu_name_label.setText(f"May be shown in your menu as: {clean(in_menu, MAX_NAME)}")
        self.form.setRowVisible(self.menu_name_label, bool(in_menu))
        replaces = self._replaces()
        self.replaces_label.setText(replaces)
        self.form.setRowVisible(self.replaces_label, bool(replaces))
        exec_text, exec_ok = self._exec_text()
        self.exec_label.setText(exec_text)
        self.exec_label.setVisible(bool(exec_text))

        mime_types = self._mime_types()
        self.register_check.setEnabled(bool(mime_types))
        self.mime_label.setText("\n".join(clean(m, 200) for m in mime_types))
        self.mime_label.setVisible(bool(mime_types))

        replaced = [p for p in paths if p.replaces_unmanaged]
        hidden = self._hidden_notices()
        warnings = [self._warning(w) for w in plan.warnings if w.code not in hidden]
        if plan.extra.get("_has_desktop_copy") and not plan.desktop_copy:
            warnings.append("The app's launcher on the Desktop goes to the trash.")
        warnings += [f"Replaces an existing item this app did not create: {clean(p.path)}"
                     for p in replaced]
        self.warnings_label.setText("\n".join(warnings))
        self.warnings_panel.setVisible(bool(warnings))

        self.action_button.setText("Replace and install" if replaced else self._action())
        self.action_button.setEnabled(
            exec_ok
            and not self._checking
            and bool(clean_name(self.name_edit.text()))
            and not plan.blockers
            and not (plan.kind == "archive" and plan.program is None))


def _version(version: str | None) -> str:
    return clean(version, 100) if version else "unknown"


class BlockedPage(QWidget):
    """Why a file cannot be installed. Deliberately has no action button."""

    back_requested = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        title = QLabel("This file cannot be installed")
        self.source_label = plain_label()
        self.reason_label = plain_label()
        content = QWidget()
        body = QVBoxLayout(content)
        body.addWidget(title)
        body.addWidget(self.source_label)
        body.addWidget(self.reason_label)
        body.addStretch()
        self.back_button = QPushButton("Back")
        self.back_button.clicked.connect(self.back_requested)
        buttons = QHBoxLayout()
        buttons.addStretch()
        buttons.addWidget(self.back_button)
        layout = QVBoxLayout(self)
        layout.addWidget(scrolling(content), 1)
        layout.addLayout(buttons)

    def load(self, source: Path, reasons: list[str]) -> None:
        self.source_label.setText(clean(source))
        self.reason_label.setText("\n".join(clean_lines(r) for r in reasons))
