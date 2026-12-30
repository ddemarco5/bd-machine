import io
import re
from pathlib import Path

import pytest

from run_log import RunLog
from ui import PlainUI, UIManager

LOG = Path("show.log")


def saved():
    """The lines of the log, without their timestamps."""
    lines = LOG.read_text(encoding="utf-8").splitlines()
    assert all(re.match(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d  ", line) for line in lines)
    return [line[21:] for line in lines]


@pytest.mark.parametrize("make_ui", [PlainUI, UIManager])
def test_logged_lines_are_saved(make_ui):
    with RunLog(LOG) as run_log:
        ui = make_ui(run_log)
        ui._out = io.StringIO()
        ui.log("\x1b[31m進撃の巨人\x1b[0m")
        assert saved()[-1] == "進撃の巨人" # already there, in case we never get to close it


def test_each_run_is_added_to_the_end():
    for name in ("first", "second"):
        with RunLog(LOG) as run_log:
            run_log.write(name)
    assert [line for line in saved() if not line.startswith("=")] == ["first", "second"]


def test_crashes_are_saved():
    with pytest.raises(ZeroDivisionError):
        with RunLog(LOG):
            1 / 0
    assert "ZeroDivisionError: division by zero" in saved()
    assert "Ended" in saved()[-1]


def test_a_log_that_cannot_be_written_does_not_stop_us():
    class FullDisk:
        def write(self, line):
            raise OSError("no space left")
    ui = PlainUI(FullDisk())
    ui._out = io.StringIO()
    ui.log("first")
    ui.log("second")
    lines = ui._out.getvalue().splitlines()
    assert "no space left" in lines[0]
    assert lines[1:] == ["first", "second"]
