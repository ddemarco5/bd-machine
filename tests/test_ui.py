import io
import sys
import threading

import pytest
from blessed import Terminal

import ui
from ui import PlainUI, UIManager, create_ui
from ui_redirector import FFmpegOutputHandler, PrintRedirector

STATS = "frame=145000 fps= 61 q=25.0 size=9000000KiB time=01:40:00.00 bitrate=18397.9kbits/s speed=2.54x"


@pytest.fixture
def panel(monkeypatch):
    """Build a UIManager for a terminal of the given size, which writes to panel._out."""
    def make(width, height=20):
        monkeypatch.setattr(Terminal, "width", property(lambda _: width))
        monkeypatch.setattr(Terminal, "height", property(lambda _: height))
        manager = UIManager()
        manager.term = Terminal(force_styling=True, stream=io.StringIO())
        manager._out = io.StringIO()
        return manager
    return make


@pytest.mark.parametrize("width", [15, 40, 60, 64, 80, 200])
@pytest.mark.parametrize("status", ["Encoding", "進撃の巨人 " * 20])
def test_panel_rows_never_wrap(panel, width, status):
    manager = panel(width)
    FFmpegOutputHandler(manager)._handle_line(STATS)
    manager.update_status(status)
    manager.append_history(-0.05)
    rows = manager._panel_rows(width)
    assert len(rows) == manager.BOTTOM_ROWS
    assert max(manager.term.length(row) for row in rows) <= width


@pytest.mark.parametrize("line, rows", [("", 1), ("a" * 10, 1), ("a" * 11, 2), ("進" * 5, 2), ("進" * 10, 3)])
def test_wrapped_lines_are_never_given_too_few_rows(panel, line, rows):
    assert panel(10)._visual_rows(line, 10) == rows


@pytest.mark.parametrize("make_ui", [PlainUI, UIManager])
def test_printing_before_the_panel_starts(monkeypatch, make_ui):
    """This used to print from inside of the redirector, and wait on itself forever."""
    monkeypatch.setattr(sys, "__stdout__", io.StringIO())
    manager = make_ui()

    def show():
        redirector = PrintRedirector(manager)
        redirector.start()
        try:
            print("hello")
        finally:
            redirector.stop()
    thread = threading.Thread(target=show, daemon=True)
    thread.start()
    thread.join(5)
    assert not thread.is_alive()
    assert manager._out.getvalue() == "hello\n"


@pytest.mark.parametrize("is_terminal, expected", [(True, UIManager), (False, PlainUI)])
def test_panel_is_only_used_in_a_terminal(monkeypatch, is_terminal, expected):
    out = io.StringIO()
    out.isatty = lambda: is_terminal
    monkeypatch.setattr(sys, "__stdout__", out)
    assert type(create_ui()) is expected


def test_plain_output_has_only_the_log(monkeypatch):
    raw = io.BytesIO()
    monkeypatch.setattr(sys, "__stdout__", io.TextIOWrapper(raw, encoding="cp1252"))
    with PlainUI() as plain:
        plain.update_status("Encoding")
        plain.update_overall_progress(1, 2)
        handler = FFmpegOutputHandler(plain, 1000)
        handler._handle_line(STATS)
        handler._handle_line("\x1b[31m進撃の巨人\x1b[0m")
    assert raw.getvalue().decode("utf-8").split() == ["進撃の巨人"]


def test_plain_ui_can_do_everything_the_panel_can():
    def public(cls):
        return {name for name in dir(cls) if not name.startswith("_") and callable(getattr(cls, name))}
    assert public(UIManager) - public(PlainUI) <= {"start", "cleanup"}


def test_questions_are_visible_when_output_goes_to_a_file(monkeypatch, capsys):
    monkeypatch.setattr(sys, "__stdout__", io.StringIO())
    monkeypatch.setattr(sys, "__stderr__", sys.stderr)
    monkeypatch.setattr("builtins.input", lambda *_: "y")
    plain = PlainUI()
    assert plain.ask("Use 2-pass encoding?") == "y"
    assert "Use 2-pass encoding?" in plain._out.getvalue()
    assert "Use 2-pass encoding?" in capsys.readouterr().err
