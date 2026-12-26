"""What the Confirm page says about an app that is installed already, offscreen."""

from __future__ import annotations

from pathlib import Path

import pytest
from PySide6.QtCore import QBuffer, QByteArray, QIODevice, QPoint, Qt
from PySide6.QtGui import QImage
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QLabel

from app_installer.model import Candidate, DesktopEntry, Notice, Plan
from test_ui_shell import (  # noqa: F401  (fixtures)
    handler, install, make_plan, make_record, source, to_confirm, window,
)


@pytest.fixture
def show(qtbot, window, handler, ctx, source):  # noqa: F811
    """Open a file whose plan has these values, with the app that it belongs to installed."""
    def open_(*, installed_name: str = "My Demo", **changes):
        def make(path: Path) -> Plan:
            return make_plan(ctx, path, **changes)

        handler.make = make
        if changes.get("mode", "install") != "install":
            record = make_record(make(source))
            record.name = installed_name
            ctx.records.records[record.id] = record
        return to_confirm(qtbot, window, source)

    return open_


def replaces(page) -> str | None:
    return page.replaces_label.text() if page.replaces_label.isVisible() else None


@pytest.mark.parametrize("mode, new, old, action, says", [
    ("install", "2.0", None, "Install", None),
    ("install", None, None, "Install", None),
    ("repair", "2.0", "2.0", "Repair", None),
    ("repair", None, None, "Repair", None),
    ("upgrade", "2.0", "1.0", "Upgrade", "My Demo 1.0"),
    ("downgrade", "1.0", "2.0", "Downgrade", "My Demo 2.0"),
    ("upgrade", "2.0", None, "Replace", "My Demo (unknown version)"),
    ("upgrade", None, "1.0", "Replace", "My Demo 1.0"),
    ("upgrade", None, None, "Replace", "My Demo (unknown version)"),
    ("downgrade", None, "1.0", "Replace", "My Demo 1.0"),
])
def test_action_and_what_is_replaced(show, mode, new, old, action, says) -> None:
    page = show(mode=mode, version=new, existing_version=old)
    assert page.action_button.text() == action and replaces(page) == says
    assert page.version_label.text() == (new or "unknown") + (
        "" if mode == "install" else f" (installed: {old or 'unknown'})")
    assert not page.keep_panel.isVisible() and page.plan.keep_installed is None


def test_replaced_name_is_plain_text(show) -> None:
    page = show(mode="upgrade", existing_version="<b>1</b>\u202e",
                installed_name="<b>My</b>\u202e")
    assert replaces(page) == "<b>My</b>\ufffd <b>1</b>\ufffd"
    assert all(label.textFormat() == Qt.TextFormat.PlainText
               for label in page.findChildren(QLabel) if "<b>" in label.text())


@pytest.mark.parametrize("keep", [True, False])
def test_the_choice_reaches_install(qtbot, window, handler, show, keep) -> None:  # noqa: F811
    page = show(mode="downgrade", version="1.0", existing_version="3.0", keep_installed=True)
    assert page.keep_panel.isVisible() and page.keep_radio.isChecked()
    assert page.keep_radio.text() == "Keep the installed program (3.0)"
    assert page.replace_radio.text() == "Put in the version from this file (1.0)"
    assert page.action_button.text() == "Repair" and replaces(page) is None
    assert "demo.AppImage (kept as it is)" in page.paths_label.text()
    page.replace_radio.click()
    assert page.action_button.text() == "Downgrade" and replaces(page) == "My Demo 3.0"
    assert "kept as it is" not in page.paths_label.text()
    if keep:
        page.keep_radio.click()
        assert page.action_button.text() == "Repair" and replaces(page) is None
    install(qtbot, window)
    assert handler.installed[0].keep_installed is keep


def test_the_choice_starts_as_the_plan_says(show) -> None:
    page = show(mode="upgrade", version="4.0", existing_version=None, keep_installed=False)
    assert page.replace_radio.isChecked() and page.plan.keep_installed is False
    assert page.keep_radio.text() == "Keep the installed program (unknown)"
    assert page.action_button.text() == "Replace"
    page = show(mode="upgrade", version="2.0", existing_version="3.0", keep_installed=True)
    assert page.keep_radio.isChecked() and page.plan.keep_installed is True
    # Nothing to ask: the choice of the plan before must not come through.
    page = show(mode="upgrade", version="4.0", existing_version="3.0")
    assert not page.keep_panel.isVisible() and page.plan.keep_installed is None


def test_versions_in_the_choice_mark_no_shortcut(show) -> None:
    page = show(mode="upgrade", version="4&5", existing_version="1&2", keep_installed=True)
    assert "(1&&2)" in page.keep_radio.text() and "(4&&5)" in page.replace_radio.text()


def test_an_unmanaged_item_comes_first(qtbot, window, handler, ctx, source) -> None:  # noqa: F811
    def make(path: Path) -> Plan:
        plan = make_plan(ctx, path, mode="upgrade", existing_version=None)
        plan.paths[3].replaces_unmanaged = True
        return plan

    handler.make = make
    assert to_confirm(qtbot, window, source).action_button.text() == "Replace and install"


def test_command_line_tool_shows_the_path_of_the_chosen_program(show, ctx) -> None:
    folder = ctx.paths.opt / "demo"
    page = show(kind="archive", program="bin/one",
                candidates=[Candidate("bin/one", 2), Candidate("bin/two", 1)],
                warnings=[Notice("command-line-tool", "old text")],
                extra={"command_line": True})
    text = page.warnings_label.text()
    assert "command-line tool" in text and "A menu entry is of little use for it." in text
    assert text.endswith(str(folder / "bin/one")) and "old text" not in text
    page.program_box.setCurrentIndex(1)
    assert page.warnings_label.text().endswith(str(folder / "bin/two"))
    assert page.action_button.isEnabled()


def test_old_launchers_are_a_question(qtbot, window, handler, show, ctx) -> None:  # noqa: F811
    page = show()
    assert not page.old_panel.isVisible()
    old = [ctx.paths.launchers / "<b>one", ctx.paths.desktop / "two"]
    page = show(old_launchers=old)
    assert page.old_panel.isVisible() and not page.old_check.isChecked()
    assert page.old_label.text() == f"This looks like the same app:\n{old[0]}\n{old[1]}"
    assert page.old_label.textFormat() == Qt.TextFormat.PlainText
    assert "otherwise both menu entries remain" in page.old_check.text()
    page.old_check.click()
    assert page.plan.trash_old_launchers is True and page.plan.old_launchers == old
    # The tick of one file must not come through to the next one.
    page = show(old_launchers=old)
    assert not page.old_check.isChecked() and page.plan.trash_old_launchers is False
    install(qtbot, window)
    assert handler.installed[0].trash_old_launchers is False


@pytest.mark.parametrize("points", [9, 14, 20])
def test_warnings_are_in_view_above_long_lists(qtbot, qapp, show, points) -> None:
    before = qapp.font()
    font = qapp.font()
    font.setPointSize(points)
    qapp.setFont(font)
    try:
        page = show(mime_types=[f"application/x-type-{n}" for n in range(40)],
                    warnings=[Notice("no-sandbox-flag", "It turns off its sandbox.")])
        area = page.scroll_area
        for _ in range(2):    # the second file is loaded while the first is scrolled down
            top = page.warnings_panel.mapTo(area.viewport(), QPoint(0, 0)).y()
            assert page.warnings_panel.isVisible() and page.ready
            assert 0 <= top and top + page.warnings_panel.height() <= area.viewport().height()
            bar = area.verticalScrollBar()
            assert bar.maximum() > 0
            bar.setValue(bar.maximum())
            page.load(page.plan)
            QTest.qWait(10)
    finally:
        qapp.setFont(before)


def test_a_translated_name_is_shown(show, ctx, monkeypatch) -> None:
    monkeypatch.setenv("LC_ALL", "en_US.UTF-8")
    monkeypatch.delenv("LANGUAGE", raising=False)
    translations = {"Name[en]": "Fire\u202efox", "Name[de]": "Anders"}
    page = show(launcher=DesktopEntry(
        app_id="demo", name="Demo", program=ctx.paths.applications / "demo.AppImage",
        args=[], icon=None, translations=translations))
    label = page.menu_name_label
    assert label.isVisible() and label.text() == "May be shown in your menu as: Fire\ufffdfox"
    assert page.name_edit.text() == page.plan.name == page.plan.original_name
    page.name_edit.setText("Mine")    # drops the translations
    assert not label.isVisible()
    page.name_edit.setText("Demo")
    assert label.isVisible()
    page.plan.launcher.translations = {"Name[en]": "Demo", "Name[de]": "Anders"}
    page.load(page.plan)
    assert not label.isVisible()


def test_invisible_characters_cannot_be_typed_into_the_name(show) -> None:
    page = show()
    page.name_edit.setText("Fire\u202efox\u200b \u200d")
    assert page.plan.name == page.plan.launcher.name == "Firefox \u200d"
    page.name_edit.setText("\u200b")
    assert not page.ready


def png(side: int) -> bytes:
    image = QImage(side, side, QImage.Format.Format_Mono)
    image.fill(0)
    data = QByteArray()
    buffer = QBuffer(data)
    buffer.open(QIODevice.OpenModeFlag.WriteOnly)
    assert image.save(buffer, "PNG")
    return bytes(data.data())


@pytest.fixture(params=["damaged", "huge"])
def unusable(request) -> bytes:
    return png(5000) if request.param == "huge" else b"\x89PNG\r\n\x1a\ngarbage"


def test_a_png_that_cannot_be_shown_is_not_installed(show, ctx, unusable) -> None:
    page = show(icon_bytes=unusable)
    assert page.plan.icon_bytes is None and page.plan.icon_ext is None
    assert [w.code for w in page.plan.warnings] == ["bad-icon"]
    assert "damaged or too large" in page.warnings_label.text()
    assert str(ctx.paths.icons) not in page.paths_label.text() and page.ready


def test_a_large_png_is_kept(show) -> None:
    icon = png(4096)
    page = show(icon_bytes=icon)
    assert page.plan.icon_bytes == icon and page.plan.warnings == []


def test_a_stored_png_that_cannot_be_shown_gives_way(show, unusable) -> None:
    own = png(8)
    page = show(icon_bytes=unusable, extra={"_vendor_icon": (own, "png")})
    assert (page.plan.icon_bytes, page.plan.icon_ext) == (own, "png")
    assert [w.code for w in page.plan.warnings] == ["bad-chosen-icon"]


def test_a_chosen_png_that_cannot_be_shown_is_refused(show, tmp_path, unusable) -> None:
    page = show()
    before = page.plan.icon_bytes
    chosen = tmp_path / "chosen.png"
    chosen.write_bytes(unusable)
    page.set_icon_file(chosen)
    assert "damaged or too large" in page.icon_error.text()
    assert page.plan.icon_bytes == before and page.ready
