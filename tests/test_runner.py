"""Running a child process for real, with Python standing in for ffmpeg."""

import subprocess
import sys

import pytest

from runner import Progress, run_tool

# As written by ffmpeg 9, twice per second
UPDATE = """\
frame=175
fps=37.50
stream_0_0_q=25.0
bitrate=3397.9kbits/s
total_size=3047424
out_time_us=30000000
out_time_ms=30000000
out_time=00:00:30.000000
speed=1.53x
progress=continue
"""


def run(code, on_progress=None):
    lines = []
    return run_tool([sys.executable, "-c", code], lines.append, on_progress), lines


def test_returns_the_exit_code_and_output():
    assert run("print('hello'); raise SystemExit(3)") == (3, ["hello"])


def test_stderr_is_included():
    assert run("import sys; print('oh no', file=sys.stderr)") == (0, ["oh no"])


def test_output_is_decoded_as_utf8_whatever_it_contains():
    _, lines = run(r"import sys; sys.stdout.buffer.write('進撃\n'.encode() + b'\x81\xff\n')")
    assert lines[0] == "進撃"
    assert len(lines) == 2


def test_carriage_returns_end_a_line_too():
    assert run(r"print('Progress: 1%\rProgress: 2%\r', end='')")[1] == ["Progress: 1%", "Progress: 2%"]


@pytest.mark.parametrize("on_progress", [None, print])
def test_child_cannot_read_the_terminal(monkeypatch, on_progress):
    """ffmpeg quits, successfully, if it reads a 'q'."""
    popen, seen = subprocess.Popen, {}
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: seen.update(k) or popen(*a, **k))
    run("pass", on_progress)
    assert seen["stdin"] == subprocess.DEVNULL


def test_progress_is_kept_apart_from_messages():
    updates = []
    result, lines = run(f"import sys; print({UPDATE!r}, end=''); print('time=1 speed=2 is a message', file=sys.stderr)", updates.append)
    assert result == 0
    assert lines == ["time=1 speed=2 is a message"]
    assert updates == [Progress(position_ms=30_000, frame=175, fps=37.5, bitrate_kbps=3397.9, speed=1.53)]


def test_progress_that_is_not_known_yet():
    fields = {"frame": "0", "fps": "0.00", "bitrate": "N/A", "out_time_us": "-9223372036854775807", "speed": "N/A"}
    assert Progress.from_ffmpeg(fields) == Progress(position_ms=0, frame=0, fps=0.0)
    assert Progress.from_ffmpeg({"out_time_us": "N/A"}) == Progress()


def test_lots_of_messages_do_not_block_the_progress():
    """A pipe that nobody reads fills up, and then the tool waits forever."""
    updates = []
    code = f"import sys\nfor _ in range(2000): print('x' * 100, file=sys.stderr); print({UPDATE!r}, end='')"
    result, lines = run(code, updates.append)
    assert (result, len(lines), len(updates)) == (0, 2000, 2000)


@pytest.mark.parametrize("stream, with_progress", [("stdout", False), ("stderr", True), ("stdout", True)])
def test_child_is_stopped_if_we_fail(monkeypatch, stream, with_progress):
    popen, children = subprocess.Popen, []
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: children.append(popen(*a, **k)) or children[0])

    def fail(_):
        raise RuntimeError
    with pytest.raises(RuntimeError):
        run_tool([sys.executable, "-c", f"import sys, time; print('progress=continue', file=sys.{stream}, flush=True); time.sleep(60)"],
                 fail, fail if with_progress else None)
    assert children[0].poll() is not None
