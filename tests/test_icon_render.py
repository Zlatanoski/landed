"""SVG icons are rendered in a child process, or refused."""

from __future__ import annotations

import base64
import os
import resource
import sys
import time
from pathlib import Path

import pytest
from PySide6.QtGui import QImage

from app_installer import svg_child
from app_installer.icon_render import RENDER_TIMEOUT, render_svg
from app_installer.system import RunError, RunResult, SubprocessRunner

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


def svg(body: str, attributes: str = 'width="8" height="8"') -> bytes:
    return (f'<svg xmlns="http://www.w3.org/2000/svg" '
            f'xmlns:xlink="http://www.w3.org/1999/xlink" {attributes}>{body}</svg>').encode()


def data_uri(mime: str, content: bytes) -> str:
    return f"data:{mime};base64,{base64.b64encode(content).decode()}"


def nested_use(depth: int) -> bytes:
    groups = ['<g id="g0"><rect width="1" height="1"/></g>']
    for level in range(1, depth + 1):
        uses = f'<use xlink:href="#g{level - 1}"/>' * 10
        groups.append(f'<g id="g{level}">{uses}</g>')
    return svg(f'<defs>{"".join(groups)}</defs><use xlink:href="#g{depth}"/>')


def test_renders_a_png_of_display_size() -> None:
    body = '<rect width="20" height="10" fill="#ff0000"/><text y="5">é</text>'
    png = render_svg(svg(body, 'width="20" height="10"'), SubprocessRunner())
    assert png is not None and png.startswith(PNG_MAGIC)
    image = QImage.fromData(png, "PNG")
    assert (image.width(), image.height()) == (64, 32)
    assert image.pixelColor(60, 30).name() == "#ff0000"


def test_how_the_child_is_started(fake_runner) -> None:
    fake_runner.script(Path(sys.executable).name, RunResult(0, PNG_MAGIC + b"x", b""))
    assert render_svg(svg(""), fake_runner) == PNG_MAGIC + b"x"
    (call,) = fake_runner.calls
    program, isolated, script = call.argv
    assert (program, isolated) == (sys.executable, "-I")
    assert os.path.isabs(script) and Path(script).is_file() and script.endswith("svg_child.py")
    assert call.stdin == svg("") and call.timeout == RENDER_TIMEOUT
    assert call.max_output <= 2**20


@pytest.mark.parametrize("reply", [
    RunResult(1, PNG_MAGIC, b""), RunResult(-9, b"", b""), RunResult(0, b"", b""),
    RunResult(0, b"<svg/>", b""), RunError("timed out"),
])
def test_any_failure_of_the_child_is_none(fake_runner, reply) -> None:
    fake_runner.script(Path(sys.executable).name, reply)
    assert render_svg(svg(""), fake_runner) is None


def test_a_slow_svg_is_stopped() -> None:
    bomb = nested_use(9)    # about 2 KB, minutes to draw
    assert len(bomb) < 4096
    started = time.monotonic()
    assert render_svg(bomb, SubprocessRunner()) is None
    assert time.monotonic() - started < RENDER_TIMEOUT + 2


def test_not_an_image() -> None:
    assert render_svg(b"<svg", SubprocessRunner()) is None
    assert render_svg(b"<?xml version='1.0'?><html/>", SubprocessRunner()) is None


@pytest.mark.parametrize("data", [
    svg('<image xlink:href="/tmp/fifo"/>'),
    svg('<image href="icon.png"/>'),
    svg('<image xlink:href="file:///etc/x.png"/>'),
    svg('<image xlink:href="&#47;tmp&#47;fifo"/>'),
    b'<?xml version="1.0"?><!DOCTYPE svg [<!ENTITY p "/tmp/fifo">]>'
    + svg('<image xlink:href="&p;"/>'),
    svg('<image xlink:href="/tmp/fifo"/>').decode().encode("utf-16"),
    svg('<rect style="fill:url(/tmp/x.svg#a)"/>'),
    svg('<style>rect { fill: url( "/tmp/x.svg#a" ) }</style>'),
    svg(f'<image href="{data_uri("image/svg+xml", svg(""))}"/>'),
    svg(f'<image href="{data_uri("image/png", svg(""))}"/>'),
    svg(f'<image href="{data_uri("image/png", PNG_MAGIC)}base64,PHN2Zz4="/>'),
    svg('<image href="DATA:image/png;base64,iVBORw0KGgo="/>'),
    b"<svg><unclosed>",
    b'<?xml-stylesheet type="text/css" href="/tmp/s.css"?>' + svg(""),
    b'<!DOCTYPE svg [<!ENTITY % q "<!ATTLIST image href CDATA \'/tmp/x.png\'>"> %q; ]>'
    + svg("<image/>"),
    b"<!DOCTYPE svg [ %q; <!ATTLIST image href CDATA '/tmp/x.png'> ]>" + svg("<image/>"),
    b"<!DOCTYPE svg SYSTEM 'x.dtd' [ %q; <!ENTITY p '/tmp/x.png'> ]>" + svg(""),
], ids=["path", "relative", "file-url", "char-refs", "entity", "utf-16", "style-url",
        "style-sheet", "data-svg", "svg-as-png", "two-payloads", "upper-case", "not-xml",
        "stylesheet-instruction", "parameter-entity", "undeclared-parameter-entity",
        "undeclared-with-external-dtd"])
def test_references_to_the_outside_are_refused(data: bytes) -> None:
    assert not svg_child._self_contained(data)    # so QtSvg never sees it
    assert render_svg(data, SubprocessRunner()) is None


def costly(kind: str) -> bytes:
    if kind == "entities":    # expat lets them grow with the size of the file
        return (b'<!DOCTYPE svg [<!ENTITY b "' + b"xy\n" * 300 + b'"><!ENTITY c "' + b"&b;" * 100
                + b'">]>' + svg(f"<!--{'p' * 5_000_000}--><desc>{'&c;' * 1500}</desc>"))
    return (b"<!DOCTYPE svg [<!ATTLIST g x CDATA '" + b"p" * 1_000_000 + b"'>]>"
            + svg("<g/>" * 2000))


@pytest.mark.parametrize("kind", ["entities", "default attribute"])
def test_an_svg_that_is_costly_to_check_is_only_read_in_the_child(kind: str) -> None:
    data = costly(kind)
    memory = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    used = time.process_time()    # of this process alone
    started = time.monotonic()
    assert render_svg(data, SubprocessRunner()) is None
    assert time.monotonic() - started < RENDER_TIMEOUT + 2
    assert time.process_time() - used < 1
    assert resource.getrusage(resource.RUSAGE_SELF).ru_maxrss - memory < 200 * 1024    # KiB


def test_references_within_the_file_are_fine() -> None:
    body = ('<defs><linearGradient id="a"><stop/></linearGradient></defs>'
            '<a xlink:href="https://example.org"><rect width="8" height="8" fill="url(#a)"/></a>'
            f'<image width="4" height="4" xlink:href="'
            f'{data_uri("image/png", _png())}"/><use href="#a"/>')
    assert render_svg(svg(body), SubprocessRunner()) is not None


def test_an_editor_doctype_and_general_entities_are_fine() -> None:
    data = (b'<?xml version="1.0"?><!-- 100% -->'
            b'<!DOCTYPE svg PUBLIC "-//W3C//DTD SVG 1.1//EN" '
            b'"http://www.w3.org/Graphics/SVG/1.1/DTD/svg11.dtd" '
            b'[<!-- %x; --><!ENTITY ns "http://www.w3.org/2000/svg">'
            b'<!ENTITY half "50&#37;">]>'
            b'<svg xmlns="&ns;" width="8" height="8"><text>% &half;</text></svg>')
    assert render_svg(data, SubprocessRunner()) is not None


def _png() -> bytes:
    png = render_svg(svg('<rect width="8" height="8"/>'), SubprocessRunner())
    assert png is not None
    return png
