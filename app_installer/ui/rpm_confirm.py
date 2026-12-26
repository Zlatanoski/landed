"""The Confirm screen for RPM packages.

Everything here comes from an untrusted package, so it is only ever shown as plain
text. Nothing can be edited, and the plan is not changed.
"""

from __future__ import annotations

from typing import Any

from PySide6.QtCore import QLocale, Signal
from PySide6.QtWidgets import (
    QCheckBox, QFormLayout, QFrame, QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget,
)

from app_installer.handlers.rpm import DROPPED
from app_installer.model import Plan
from app_installer.ui.confirm_page import SAFETY_NOTE, clean, plain_label, scrolling

_ACTIONS = {"install": "Install", "repair": "Reinstall",
            "upgrade": "Upgrade", "downgrade": "Downgrade"}
_VERBS = {"install": "install", "install-dependency": "install", "install-weak": "install",
          "upgrade": "upgrade", "downgrade": "downgrade", "reinstall": "reinstall"}
_GOOD = "background: #d1e7dd; color: #0a3622; border: 1px solid #479f76; padding: 2px;"
_DOUBTFUL = "background: #f8d7da; color: #58151c; border: 1px solid #dc6b76; padding: 2px;"
_SIGNATURES = {
    "trusted": ("Signed with a key that this computer trusts", _GOOD),
    "unknown-key": ("Signed with a key that this computer does not know", _DOUBTFUL),
    "unsigned": ("Not signed", _DOUBTFUL),
}


class RpmConfirmPage(QWidget):
    """Shows an RPM Plan. Used by the window like ConfirmPage."""

    cancel_requested = Signal()
    install_requested = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.plan: Plan | None = None

        self.name_label = plain_label()
        self.version_label = plain_label()
        self.type_label = plain_label()
        self.vendor_label = plain_label()
        self.summary_label = plain_label()
        self.license_label = plain_label()
        self.size_label = plain_label()
        self.scripts_label = plain_label()
        self.source_label = plain_label()
        self.hash_label = plain_label()
        self.signature_label = plain_label()
        self.changes_label = plain_label()

        self.warnings_panel = QFrame()
        self.warnings_panel.setObjectName("warnings")
        self.warnings_panel.setStyleSheet(
            "QFrame#warnings { background: #fff3cd; border: 1px solid #d39e00; }"
            "QFrame#warnings QLabel { color: #533f03; }")
        self.warnings_label = plain_label()
        QVBoxLayout(self.warnings_panel).addWidget(self.warnings_label)
        self.trust_check = QCheckBox("I trust this file")
        self.trust_check.toggled.connect(self._refresh)

        self.cancel_button = QPushButton("Cancel")
        self.cancel_button.clicked.connect(self.cancel_requested)
        self.action_button = QPushButton("Install")
        self.action_button.setEnabled(False)
        self.action_button.clicked.connect(self.install_requested)

        content = QWidget()
        body = QVBoxLayout(content)
        body.addWidget(self.warnings_panel)    # first, as in ConfirmPage
        form = QFormLayout()
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        form.addRow("Name", self.name_label)
        form.addRow("Version", self.version_label)
        form.addRow("Type", self.type_label)
        form.addRow("Signature", self.signature_label)
        form.addRow("Vendor", self.vendor_label)
        form.addRow("Summary", self.summary_label)
        form.addRow("License", self.license_label)
        form.addRow("Size", self.size_label)
        form.addRow("Install scripts", self.scripts_label)
        form.addRow("Source", self.source_label)
        form.addRow("SHA-256", self.hash_label)
        body.addLayout(form)
        body.addWidget(QLabel("What will happen"))
        body.addWidget(self.changes_label)
        body.addStretch()

        buttons = QHBoxLayout()
        buttons.addWidget(self.trust_check)    # always in view, next to what it unlocks
        buttons.addStretch()
        buttons.addWidget(self.cancel_button)
        buttons.addWidget(self.action_button)
        layout = QVBoxLayout(self)
        self.scroll_area = scrolling(content)
        layout.addWidget(self.scroll_area, 1)
        layout.addWidget(plain_label(SAFETY_NOTE))
        layout.addLayout(buttons)

    def load(self, plan: Plan) -> None:
        self.plan = plan
        extra = plan.extra
        self.name_label.setText(clean(plan.name, 200))
        version = clean(plan.version or "unknown", 200)
        if plan.existing_version:
            version = f"{clean(plan.existing_version, 200)} (installed) → {version}"
        self.version_label.setText(version)
        self.type_label.setText(f"RPM package for {clean(extra.get('arch'), 50)}")
        # The vendor is only what the package claims.
        self.vendor_label.setText(clean(extra.get("_vendor") or "not stated", 300))
        self.summary_label.setText(clean(extra.get("_summary") or "none", 500))
        self.license_label.setText(clean(extra.get("_license") or "not stated", 300))
        size = QLocale().formattedDataSize(extra.get("_size") or 0)
        self.size_label.setText(f"{size} installed, {extra.get('_file_count', 0)} files")
        self.scripts_label.setText(
            "Yes, they run as root" if extra.get("_has_scripts") else "No")
        self.source_label.setText(clean(plan.source))
        self.hash_label.setText(clean(plan.source_sha256[:12], 12))

        text, style = _SIGNATURES.get(extra.get("signature"), ("Not checked", _DOUBTFUL))
        self.signature_label.setText(text)
        self.signature_label.setStyleSheet(style)
        self.trust_check.setChecked(False)    # never carried over from another file
        self.trust_check.setVisible(not self._trusted)

        self.changes_label.setText(_changes_text(extra.get("_changes", [])))
        self.warnings_label.setText("\n".join(clean(w.message) for w in plan.warnings))
        self.warnings_panel.setVisible(bool(plan.warnings))
        self.action_button.setText(_ACTIONS[plan.mode])
        self._refresh()
        self.scroll_area.verticalScrollBar().setValue(0)    # not where the last file was left

    @property
    def ready(self) -> bool:
        return self.action_button.isEnabled()

    @property
    def _trusted(self) -> bool:
        return self.plan is not None and self.plan.extra.get("signature") == "trusted"

    def _refresh(self) -> None:
        self.action_button.setEnabled(
            self.plan is not None and not self.plan.blockers
            and (self._trusted or self.trust_check.isChecked()))


def _changes_text(rows: list[list[Any]]) -> str:
    """The preview rows (see handlers/rpm.py), grouped."""
    this, updated, new = [], [], []
    for action, name, evr, arch, repo, replaces in rows:
        old = ", ".join(clean(version, 200).removeprefix("0:")
                        for other, version, _ in replaces if other == name)
        text = (f"    {_VERBS.get(action, clean(action, 50))} {clean(name, 200)}.{clean(arch, 50)} "
                + (f"{old} → " if old else "") + clean(evr, 200).removeprefix("0:"))
        if repo == DROPPED:
            this.append(text)
        else:
            text += f" (from {clean(repo, 100)})"
            (new if _VERBS.get(action) == "install" else updated).append(text)
    lines = ["This package:", *this]
    if updated:
        lines += ["Updated:", *updated]
    if new:
        lines += ["Newly installed:", *new,
                  "These stay installed if you uninstall this package later."]
    return "\n".join(lines)
