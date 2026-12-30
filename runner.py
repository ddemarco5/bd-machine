"""
Runs external tools and reports what they say. Knows nothing about the UI, callers
pass in functions to receive each line of output and ffmpeg's progress.
"""

import subprocess
import threading
from dataclasses import dataclass

# Makes ffmpeg write its progress to stdout, leaving stderr for messages
FFMPEG_PROGRESS_ARGS = ("-nostats", "-progress", "pipe:1")


@dataclass(frozen=True)
class Progress:
    """How far along ffmpeg is. Anything it doesn't know (yet) is None."""
    position_ms: float = 0.0    # how much of the output's duration is done
    frame: int | None = None
    fps: float | None = None
    bitrate_kbps: float | None = None
    speed: float | None = None  # 2.0 is twice as fast as playing it

    @classmethod
    def from_ffmpeg(cls, fields: dict):
        def number(key, suffix=""):
            try:
                return float(fields[key].strip().removesuffix(suffix))
            except (KeyError, ValueError): # not reported, or "N/A"
                return None
        frame = number("frame")
        return cls(position_ms=max(0.0, (number("out_time_us") or 0.0) / 1000), # can start out negative
                   frame=None if frame is None else int(frame),
                   fps=number("fps"),
                   bitrate_kbps=number("bitrate", "kbits/s"),
                   speed=number("speed", "x"))


def run_tool(command: list, on_line, on_progress=None) -> int:
    """Run `command` and return its exit code, calling `on_line` with each line of output.

    With `on_progress`, stdout has to be ffmpeg's -progress output (see FFMPEG_PROGRESS_ARGS),
    and it's called with a Progress for each update. `on_line` then gets stderr, from another
    thread.

    If anything interrupts us (Ctrl-C included) the child process is terminated (and killed
    if it doesn't exit promptly) before the exception propagates.
    """
    with subprocess.Popen(
        command,
        # ffmpeg reads single-key commands from an inherited stdin; a stray
        # 'q' would end the encode early and still exit 0.
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT if on_progress is None else subprocess.PIPE,
        encoding="utf-8",
        errors="replace",
    ) as proc:
        try:
            if on_progress is None:
                _read_lines(proc.stdout, on_line)
            else:
                _read_progress_and_lines(proc, on_line, on_progress)
            return proc.wait()
        except BaseException:
            proc.terminate()
            try:
                proc.wait(timeout=30)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
            raise


def _read_lines(stream, on_line):
    # Also splits on \r, which mkvmerge ends its progress with
    for line in stream:
        line = line.rstrip()
        if line:
            on_line(line)


def _read_progress_and_lines(proc, on_line, on_progress):
    # Each pipe needs its own reader, as ffmpeg stops when either one is full
    errors = []

    def read_stderr():
        try:
            _read_lines(proc.stderr, on_line)
        except BaseException as e:
            errors.append(e)
            proc.terminate() # nobody is reading its messages any more

    reader = threading.Thread(target=read_stderr, daemon=True, name="tool-stderr")
    reader.start()
    fields = {}
    for line in proc.stdout:
        key, _, value = line.strip().partition("=")
        fields[key] = value
        if key == "progress": # always the last one of an update
            on_progress(Progress.from_ffmpeg(fields))
            fields = {}
    reader.join()
    if errors:
        raise errors[0]
