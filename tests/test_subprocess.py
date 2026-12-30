"""Running a child process for real, with Python standing in for ffmpeg."""

import subprocess
import sys
from unittest.mock import MagicMock

import pytest

from ui_redirector import FFmpegOutputHandler


def run(code, **kwargs):
    ui = MagicMock()
    ui.term.on_color.return_value = str # no styling
    result = FFmpegOutputHandler(ui, **kwargs).run_command([sys.executable, "-c", code])
    return result, [call.args[0] for call in ui.log.call_args_list], ui


def test_returns_the_exit_code_and_logs_output():
    result, log, _ = run("print('hello'); raise SystemExit(3)")
    assert (result, log) == (3, ["hello"])


def test_output_is_decoded_as_utf8_whatever_it_contains():
    _, log, _ = run(r"import sys; sys.stdout.buffer.write('進撃\n'.encode() + b'\x81\xff\n')")
    assert log[0] == "進撃"
    assert len(log) == 2


def test_child_cannot_read_the_terminal(monkeypatch):
    """ffmpeg quits, successfully, if it reads a 'q'."""
    popen, seen = subprocess.Popen, {}
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: seen.update(k) or popen(*a, **k))
    run("pass")
    assert seen["stdin"] == subprocess.DEVNULL


def test_progress_updates_the_bar_instead_of_the_log():
    line = "frame=  175 fps= 37 q=25.0 size=2976KiB time=00:00:30.00 bitrate=3397.9kbits/s speed=1.53x"
    _, log, ui = run(f"print({line!r}, end='\\r')", episode_duration_ms=60_000)
    assert log == []
    assert [call.args[0] for call in ui.update_episode_progress.call_args_list] == [0.0, 50.0]


def test_old_numbers_are_cleared():
    stats = "print('time=00:00:30.00 speed=1.53x')"
    _, _, ui = run(stats, episode_duration_ms=60_000)
    assert ui.update_ffmpeg_status.call_args.args == ("",)
    # Tools that don't report progress leave the bar alone, as muxing follows a finished encode
    _, _, ui = run("print('muxing')")
    ui.update_episode_progress.assert_not_called()


def test_child_is_stopped_if_we_fail(monkeypatch):
    popen, children = subprocess.Popen, []
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: children.append(popen(*a, **k)) or children[0])
    ui = MagicMock()
    ui.log.side_effect = RuntimeError
    with pytest.raises(RuntimeError):
        FFmpegOutputHandler(ui).run_command(
            [sys.executable, "-uc", "import time; print('x', flush=True); time.sleep(60)"])
    assert children[0].poll() is not None
