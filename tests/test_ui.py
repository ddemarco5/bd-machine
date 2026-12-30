import io
import os
import sys
import threading

import pytest
from blessed import Terminal

import ui
from runner import Progress
from ui import LogKind, PlainUI, UIManager, create_ui
from ui_redirector import PrintRedirector

STATS = Progress(position_ms=6_005_000, frame=145000, fps=61.2, bitrate_kbps=18397.9, speed=2.54)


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
    manager.update_encode_stats(STATS)
    manager.update_status(status)
    manager.append_history(-0.05)
    rows = manager._panel_rows(width)
    assert len(rows) == manager.BOTTOM_ROWS
    assert max(manager.term.length(row) for row in rows) <= width


def test_stats_columns_keep_their_width(panel):
    manager = panel(120)
    manager.update_encode_stats(STATS)
    text = manager.term.strip_seqs(manager._status_row(120))
    for expected in ("frame 145000", " 61 fps", "18397.9 kbits/s", "t= 1:40:05", "2.54x"):
        assert expected in text
    width = manager.term.length(manager._stats_text(120))
    manager.update_encode_stats(Progress()) # nothing known yet
    assert manager.term.length(manager._stats_text(120)) == width


@pytest.mark.parametrize("width, stats", [
    (110, ["frame", "fps", "kbits/s", "t=", "2.54x"]),
    (80, ["fps", "kbits/s", "2.54x"]),
    (45, []),
])
def test_narrow_windows_drop_stats_to_keep_the_status(panel, width, stats):
    manager = panel(width)
    manager.update_encode_stats(STATS, duration_ms=1)
    manager.update_status("Encoding video with CRF 19.75")
    status = rows(manager, width)[1]
    assert "Encoding video with CRF 19.75" in status
    assert [stat for stat in ("frame", "fps", "kbits/s", "t=", "2.54x") if stat in status] == stats


@pytest.mark.parametrize("width, file, overall, history", [
    (80, "0:15:00 left", "3/12, 4:15:00 left", "elapsed"),
    (50, "0:15:00 left", "3/12", "Pass 5"),
    (30, "%", "%", "%"),
])
def test_narrow_windows_shorten_the_details(panel, width, file, overall, history):
    manager = panel(width)
    manager.update_pass(5)
    manager.update_overall_progress(3, 12, later_ms=8 * 3_600_000)
    manager.update_encode_stats(Progress(position_ms=1_800_000, speed=2.0), duration_ms=3_600_000)
    bars = rows(manager, width)[2:]
    assert [bar.endswith(end) for bar, end in zip(bars, (file, overall, history))] == [True] * 3, bars
    assert all(bar.index("]") - bar.index("[") > 10 for bar in bars)

def rows(manager, width=120):
    return [manager.term.strip_seqs(row) for row in manager._panel_rows(width)]


def test_time_left_for_the_file_and_the_pass(panel):
    manager = panel(120)
    manager.update_pass(5)
    manager.update_overall_progress(3, 12, later_ms=8 * 3_600_000)
    manager.update_encode_stats(Progress(position_ms=1_800_000, speed=2.0), duration_ms=3_600_000)
    _, _, file, overall, history = rows(manager)
    assert file.endswith("%  0:15:00 left")
    assert overall.endswith("%  3/12, 4:15:00 left")
    assert "Pass 5, 0:00:0" in history and history.endswith(" elapsed")


def test_overall_moves_with_the_current_file(panel):
    manager = panel(120)

    def overall():
        return int(rows(manager)[3].split("]")[1].split("%")[0])
    assert overall() == 0 # nothing to do yet
    seen = []
    for done in (0, 1):
        manager.update_overall_progress(done, 2)
        seen.append(overall()) # the last file's 100% doesn't count towards the next one
        for percent in (50, 100):
            manager.update_file_progress(percent)
            seen.append(overall())
    assert seen == [0, 25, 50, 50, 75, 100]

    manager.update_overall_progress(0, 2) # the next pass
    assert overall() == 0


def test_overall_does_not_go_back_for_the_muxing(panel):
    manager = panel(120)
    manager.update_overall_progress(0, 2)
    seen = []
    for task in ("File", "Mux"):
        manager.update_task(task, 1, 2)
        for percent in (0, 50, 100):
            manager.update_file_progress(percent)
            seen.append(round(manager._overall_pct()))
    assert seen == [0, 25, 50, 50, 50, 50]


def test_a_new_task_starts_from_nothing_and_its_name_fits(panel):
    manager = panel(120)
    manager.update_file_progress(100)
    manager.update_task("Profile", 2, 4)
    assert rows(manager)[2].startswith("Profile 2/4: [")
    assert "]   0%" in rows(manager)[2]


@pytest.mark.parametrize("progress, duration", [
    (None, 1000), (Progress(), 1000), (Progress(speed=0.0), 1000), (Progress(speed=2.0), 0)])
def test_no_time_left_until_we_can_tell(panel, progress, duration):
    manager = panel(120)
    manager.update_pass(1)
    manager.update_encode_stats(progress, duration)
    assert not any("left" in row for row in rows(manager))


def test_bars_stay_put_as_times_change(panel):
    manager = panel(100)
    manager.update_pass(1)
    before = [row.index("]") for row in rows(manager, 100)[2:]]
    manager.update_encode_stats(Progress(speed=1.0), duration_ms=20 * 3_600_000)
    manager._started -= 30 * 3600
    assert [row.index("]") for row in rows(manager, 100)[2:]] == before
    assert len(set(before)) == 1


def test_clock_ticks_except_while_asking(panel, monkeypatch):
    manager = panel(80)
    manager._running = True
    drawn = []
    manager._refresh_panel = lambda: drawn.append(1)
    manager._tick()
    assert len(drawn) == 1
    monkeypatch.setattr("builtins.input", lambda *_: manager._tick() or "y")
    assert manager.ask("Well?") == "y"
    assert len(drawn) == 1
    manager._tick()
    assert len(drawn) == 2


def test_every_update_is_a_single_synchronized_write(panel):
    manager = panel(80)
    manager._running = True
    writes = []
    manager._write = writes.append
    manager.log("hello")
    manager.update_status("Encoding")
    manager._on_resize()
    assert len(writes) == 3
    assert all(w.startswith(manager.SYNC_START) and w.endswith(manager.SYNC_END) for w in writes)


@pytest.mark.parametrize("attempts, blocks", [
    (0, []), (1, [20]), (2, [9, 10]), (3, [6, 6, 6]), (6, [2, 3, 2, 3, 2, 3]),
    (7, [20]), (20, [20]), (50, [20]), # no room to keep them apart
])
def test_history_fills_its_bar(panel, attempts, blocks):
    manager = panel(80)
    manager.set_history([0.05] * attempts)
    bar = manager.term.strip_seqs(manager._history_bar(20))
    inside = bar[1:bar.index("]")]
    assert len(inside) == 20
    assert [len(block) for block in inside.split()] == blocks


def test_history_shows_the_latest_attempts_in_order(panel):
    manager = panel(80)
    manager.set_history([0.25] * 5 + [-0.25] * 2 + [0.25])
    red, green = (manager.term.color_rgb(*rgb)(manager.BAR_CHAR) for rgb in ((255, 0, 0), (0, 255, 0)))
    assert manager._history_bar(3) == f"[{green}{green}{red}]  25%"


def test_log_colours_survive_a_resize(panel):
    manager = panel(80)
    manager._running = True
    print_to = PrintRedirector(manager)
    print_to.write("from us\n")
    manager.log_tool("from ffmpeg")
    manager.log("ERROR: oh no", LogKind.ERROR)
    expected = [manager.term.color_rgb(*manager.LOG_COLORS[kind])(line) for line, kind in (
        ("from us", LogKind.MESSAGE), ("from ffmpeg", LogKind.TOOL), ("ERROR: oh no", LogKind.ERROR))]
    assert len({line.split("m")[0] for line in expected}) == 3
    assert all(line in manager._out.getvalue() for line in expected)
    manager._out = io.StringIO()
    manager._on_resize()
    assert all(line in manager._out.getvalue() for line in expected)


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


@pytest.fixture
def terminal(monkeypatch):
    """Makes stdout look like a terminal."""
    out = io.StringIO()
    out.isatty = lambda: True
    out.fileno = lambda: 1
    monkeypatch.setattr(sys, "__stdout__", out)
    monkeypatch.setattr(ui.os, "get_terminal_size", lambda _: (80, 20))
    return out


def test_panel_is_used_in_a_terminal(terminal):
    assert type(create_ui()) is UIManager


def test_plain_ui_is_used_for_files(terminal):
    terminal.isatty = lambda: False
    assert type(create_ui()) is PlainUI


def test_plain_ui_is_used_for_nul(monkeypatch):
    """Windows says that NUL is a terminal, but it doesn't have a size."""
    with open(os.devnull, "w") as nul:
        assert not ui._is_terminal(nul)
        monkeypatch.setattr(sys, "__stdout__", nul)
        assert type(create_ui()) is PlainUI


def test_plain_ui_is_used_without_a_keyboard(terminal, monkeypatch):
    """blessed asks the terminal about itself, which fails when stdin is NUL."""
    def fail(self, *_, **kwargs):
        if kwargs.get("force_styling", False) is not None:
            raise OSError("The handle is invalid")
    monkeypatch.setattr(ui, "Terminal", type("Terminal", (), {"__init__": fail}))
    assert type(create_ui()) is PlainUI


def test_plain_output_has_only_the_log(monkeypatch):
    raw = io.BytesIO()
    monkeypatch.setattr(sys, "__stdout__", io.TextIOWrapper(raw, encoding="cp1252"))
    with PlainUI() as plain:
        plain.update_status("Encoding")
        plain.update_overall_progress(1, 2)
        plain.update_encode_stats(STATS)
        plain.log("\x1b[31m進撃の巨人\x1b[0m")
        plain.log_tool("Done.")
        plain.log("ERROR", LogKind.ERROR)
    assert raw.getvalue().decode("utf-8").split() == ["進撃の巨人", "Done.", "ERROR"]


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
