"""
Terminal UI. create_ui() picks between UIManager, a panel of progress bars below
a scrolling log, and PlainUI, which only writes the log.

Layout of the panel (top to bottom):
    [ scrollback region      ]   <- native terminal scroll (bottom-up)
    [ ─────────────────────── ]   <- separator
    [ Status:    <text>       ]
    [ <file label> [bar] NNN% ]
    [ Overall:   [bar] NNN%   ]
    [ History:   <blocks>     ]

The scrollback uses a DECSTBM scrolling region so new log lines scroll
naturally from the bottom up without any manual redraw. The 5 bottom
rows live outside the scrolling region and are only rewritten on status
or progress updates, so full-screen repaints never occur.
"""

import os
import sys
import threading
import time
from collections import deque
from enum import Enum, auto

from blessed import Terminal

from runner import Progress


class LogKind(Enum):
    """What a log line is, which decides its colour."""
    MESSAGE = auto()    # from us, including everything we print
    TOOL = auto()       # output of ffmpeg, mkvmerge, etc.
    ERROR = auto()      # why we had to stop


def create_ui(run_log=None):
    """The panel needs a terminal, so only write the log if we're going to a file or pipe.

    Everything logged is also saved to `run_log`, if there is one.
    """
    if _is_terminal(sys.__stdout__):
        try:
            return UIManager(run_log)
        except OSError:
            pass # there's no keyboard, blessed can't ask the terminal about itself without one
    return PlainUI(run_log)


def _is_terminal(stream):
    try:
        os.get_terminal_size(stream.fileno()) # Windows says that NUL is a terminal too
    except OSError:
        return False
    return stream.isatty()


class PlainUI:
    """
    Writes log lines and ignores progress. Also defines everything a UI has to
    be able to do, for UIManager to build on.
    """

    def __init__(self, run_log=None):
        self._run_log = run_log
        # force_styling=None turns off all styling
        self.term = Terminal(force_styling=None)
        # Always write to the real stdout so we bypass any redirector.
        self._out = sys.__stdout__
        # Files and pipes default to the system's encoding, which can't write every filename
        if hasattr(self._out, "reconfigure"):
            self._out.reconfigure(encoding="utf-8", errors="replace")

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def log(self, message: str, kind: LogKind = LogKind.MESSAGE):
        msg = self.term.strip_seqs(message).rstrip()
        self._save(msg)
        self._write(msg + "\n")

    def log_tool(self, line: str):
        """Log a line of an external tool's output."""
        self.log(line, LogKind.TOOL)

    def ask(self, question: str) -> str:
        """Ask the user something, and return what they type."""
        self.log(question)
        # The log isn't on screen, so they'd have no idea that we're waiting for them
        print(question, file=sys.__stderr__, flush=True)
        return input()

    def update_status(self, text: str):
        pass

    def update_encode_stats(self, progress: Progress | None, duration_ms: float = 0):
        pass

    def update_task(self, name: str, number: int, total: int):
        pass

    def update_file_progress(self, percent: float):
        pass

    def update_overall_progress(self, current: int, total: int, later_ms: float = 0):
        pass

    def update_pass(self, number: int):
        pass

    def append_history(self, percent_off: float):
        pass

    def set_history(self, values):
        pass

    def _save(self, line: str):
        if self._run_log is None:
            return
        try:
            self._run_log.write(line)
        except OSError as e:
            # Not worth stopping an encode for
            self._run_log = None
            self.log(f"Couldn't write to the log file, it won't have anything after this: {e}")

    def _write(self, s: str):
        self._out.write(s)
        self._out.flush()


class UIManager(PlainUI):
    BOTTOM_ROWS = 5         # separator + status + file bar + overall bar + history bar
    LABEL_W = 13            # fixed left-column width so bars line up
    # Fixed right-column widths, so bars don't move as times change
    DETAILS_W = 24
    SHORT_DETAILS_W = 12    # used when there's no room for a proper bar otherwise
    BAR_MIN_W = 10
    STATUS_MIN_W = 32       # stats are dropped to leave this much for the status text
    # Which encode stats go first when there's no room: frame, position, bitrate, fps, speed
    STATS_DROP_ORDER = (0, 3, 2, 1, 4)
    BAR_CHAR = '█'
    FILL_FG = (180, 180, 180)   # light grey for filled portion
    EMPTY_FG = (55, 55, 55)     # dim grey for unfilled portion
    SCROLLBACK_MAX = 1000   # bounded history kept for repaint on resize
    HISTORY_MAX = 2000      # bounded size-error history for the History bar
    HIST_SAT_CAP = 0.25     # |percent_off| at which block colour is fully saturated
    LOG_COLORS = {          # rgb for scrollback text colour
        LogKind.MESSAGE: (170, 170, 170),
        LogKind.TOOL: (110, 110, 110),
        LogKind.ERROR: (230, 90, 90),
    }
    DIV_CHAR = '━'          # heavy horizontal box-drawing char
    # Subtle grey-gradient background per encode stat (xterm 256-color indices).
    # Picked as a gentle ramp down from the center; tweak to taste.
    STATS_BG = (234, 236, 234, 236, 234)
    # Terminals that know these show everything in between at once, so it can't flicker.
    # The rest ignore them. (blessed's synchronized_output() asks the terminal if it does
    # on every use, which waits for and reads from the keyboard.)
    SYNC_START, SYNC_END = "\x1b[?2026h", "\x1b[?2026l"

    def __init__(self, run_log=None):
        super().__init__(run_log)
        self.term = Terminal()
        self._lock = threading.RLock()
        self._status = "Initializing..."
        self._stats = None      # Progress of the running ffmpeg
        self._duration_ms = 0   # how long its output will be, 0 if unknown
        self._later_ms = 0      # total duration of the files after this one
        self._pass = None
        self._started = time.monotonic()
        self._asking = False
        self._file_text = "No file"
        self._file_pct = 0.0
        self._file_done = 0.0   # the furthest that got during this file
        self._ov_current = 0    # finished files
        self._ov_total = 0
        self._running = False
        self._size = (0, 0)
        self._scrollback = deque(maxlen=self.SCROLLBACK_MAX)  # (line, LogKind)
        self._history = deque(maxlen=self.HISTORY_MAX)
        self._divider_cache = ("", 0)  # (rendered_string, width)
        self._resize_stop = threading.Event()
        self._resize_thread = None

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, *_):
        self.cleanup()
        return False

    # ---- lifecycle ----------------------------------------------------

    def start(self):
        self._running = True
        self._started = time.monotonic()
        self._size = (self.term.width, self.term.height)
        self._paint(self.term.hide_cursor, self.term.clear, self._scroll_region(),
                    self._panel(), self._park_cursor())
        # Start cross-platform resize watcher (polls terminal size).
        self._resize_stop.clear()
        self._resize_thread = threading.Thread(
            target=self._watch_resize, daemon=True, name="ui-resize-watch")
        self._resize_thread.start()

    def cleanup(self):
        if not self._running:
            return
        self._running = False
        # Stop resize watcher.
        self._resize_stop.set()
        if self._resize_thread and self._resize_thread.is_alive():
            self._resize_thread.join(timeout=1.0)
        self._resize_thread = None
        # Reset scroll region, restore cursor, move below UI.
        self._write(self._full_scroll_region() + self.term.normal_cursor
                    + self.term.move_xy(0, self.term.height - 1) + "\n")

    # ---- geometry -----------------------------------------------------

    def _scroll_bot_row(self):
        """0-indexed last row of the scrolling region."""
        return self.term.height - self.BOTTOM_ROWS - 1

    # Like everything below that draws, these return what to write, for _paint()

    def _scroll_region(self):
        return self.term.change_scroll_region(0, self._scroll_bot_row())

    def _full_scroll_region(self):
        return self.term.change_scroll_region(0, self.term.height - 1)

    def _park_cursor(self):
        return self.term.move_xy(0, self._scroll_bot_row())

    def _watch_resize(self):
        """Poll terminal size; on change, re-flow the UI. Also keeps the clock ticking.

        blessed's `notify_on_resize()` helper requires an input loop via
        `term.inkey()` which would consume keystrokes, so we poll instead.
        `term.width` / `term.height` delegate to `shutil.get_terminal_size()`,
        which works on both POSIX and Windows without SIGWINCH.
        """
        shown = 0
        while not self._resize_stop.wait(0.2):
            elapsed = int(self._elapsed())
            if elapsed != shown:
                shown = elapsed
                self._tick()
            try:
                size = (self.term.width, self.term.height)
            except Exception:
                continue
            if size != self._size and size[0] > 0 and size[1] > 0:
                self._size = size
                self._on_resize()

    def _elapsed(self):
        return time.monotonic() - self._started

    def _tick(self):
        with self._lock:
            # Drawing moves the cursor, which would be in the middle of what they're typing
            if not self._asking:
                self._refresh_panel()

    def _on_resize(self):
        if not self._running:
            return
        with self._lock:
            # Full repaint: clear the screen, re-establish the scroll region,
            # replay the tail of the scrollback buffer into it, and redraw
            # the bottom panel.
            self._divider_cache = ("", 0)  # width changed; rebuild on demand
            self._paint(self._full_scroll_region(), self.term.clear, self._scroll_region(),
                        self._replay_scrollback(), self._panel(), self._park_cursor())

    def _visual_rows(self, line, w):
        """The most rows `line` can occupy after terminal autowrap at width `w`."""
        if w <= 1 or not line:
            return 1
        length = self.term.length(line)
        if length != len(line):
            # Wide characters can't be split, so may leave the last column of a row empty
            w -= 1
        return (length + w - 1) // w

    def _replay_scrollback(self):
        """Paint the last N lines of scrollback into the scroll region.

        Lines are written whole and the terminal's autowrap is allowed to
        flow them across multiple rows, so copy/paste preserves them as
        single lines.
        """
        w = self.term.width
        region_h = self._scroll_bot_row() + 1  # rows 0.._scroll_bot_row inclusive
        if region_h <= 0:
            return ""
        # Walk scrollback from newest to oldest, accumulating whole lines
        # whose combined visual rows fit in the region.
        selected = []
        used = 0
        for line, kind in reversed(self._scrollback):
            n = self._visual_rows(line, w)
            if used + n > region_h:
                break
            selected.append((line, kind, n))
            used += n
        selected.reverse()
        # Place the tail flush to the bottom of the region.
        row = region_h - used
        out = []
        for line, kind, n in selected:
            out.append(self.term.move_xy(0, row)
                       + self.term.clear_eol + self._style_log(line, kind))
            row += n
        return "".join(out)

    # ---- drawing ------------------------------------------------------

    def _history_bar(self, width):
        """A block for each attempt, oldest first, which together fill the bar."""
        width = max(3, width)
        vals = list(self._history)[-width:]
        t = self.term
        parts = []
        # Attempts can have the same colour, so keep them apart if there's room
        gap = 1 if width >= 3 * len(vals) else 0
        for i, v in enumerate(vals):
            # Rounding the edges instead of the size leaves nothing over at the end
            start, end = ((width + gap) * edge // len(vals) for edge in (i, i + 1))
            intensity = min(1.0, abs(v) / self.HIST_SAT_CAP)
            c = int(50 + 205 * intensity)
            rgb = (c, 0, 0) if v > 0 else (0, c, 0)
            parts.append(t.color_rgb(*rgb)(self.BAR_CHAR * (end - start - gap)))
        pct = vals[-1] * 100 if vals else 0.0
        return f"[{(' ' * gap).join(parts) or ' ' * width}] {pct:3.0f}%"

    def _bar(self, pct, width):
        width = max(3, width)
        filled = int(width * pct / 100)
        t = self.term
        fill = t.color_rgb(*self.FILL_FG)(self.BAR_CHAR * filled)
        empty = t.color_rgb(*self.EMPTY_FG)(self.BAR_CHAR * (width - filled))
        return f"[{fill}{empty}] {pct:3.0f}%"

    def _divider(self, w):
        """Build a styled divider line with a horizontal grey gradient.

        Dark at the edges, brighter in the centre; cached per width so it's
        only recomputed on resize rather than every panel refresh.
        """
        cached, cached_w = self._divider_cache
        if cached_w == w and cached:
            return cached
        t = self.term
        parts = []
        denom = max(1, w - 1)
        for i in range(w):
            # x: 0 at edges, 1 at center
            x = 1.0 - abs((i / denom) - 0.5) * 2
            v = int(40 + x * 120)  # grey ramp 40..160
            parts.append(t.color_rgb(v, v, v)(self.DIV_CHAR))
        rendered = "".join(parts)
        self._divider_cache = (rendered, w)
        return rendered

    def _style_log(self, line, kind):
        return self.term.color_rgb(*self.LOG_COLORS[kind])(line)

    def _label(self, text):
        """Truncate/pad a label to LABEL_W chars so bars line up."""
        text = text[:self.LABEL_W - 1]
        return f"{text:<{self.LABEL_W}}"

    @staticmethod
    def _time(seconds):
        minutes, seconds = divmod(int(seconds), 60)
        return f"{minutes // 60}:{minutes % 60:02}:{seconds:02}"

    def _times_left(self):
        """How long this file and this pass will still take, "" where we can't tell."""
        if self._stats is None or not self._stats.speed or not self._duration_ms:
            return "", ""
        left = max(0.0, self._duration_ms - self._stats.position_ms)
        return tuple(f"{self._time(ms / self._stats.speed / 1000)} left" for ms in (left, left + self._later_ms))

    def _stats_text(self, w):
        """The encode stats that fit in `w`, in fixed-width columns so they don't jitter."""
        def show(value, fmt):
            return "-" if value is None else format(value, fmt)
        p = self._stats
        cells = (
            f"frame {show(p.frame, ''):>6}",
            f"{show(p.fps, '.0f'):>3} fps",
            f"{show(p.bitrate_kbps, '.1f'):>7} kbits/s",
            f"t={self._time(p.position_ms / 1000):>8}",
            f"{show(p.speed, '.2f'):>5}x",
        )
        shown = dict(enumerate(f" {cell} " for cell in cells))
        for i in self.STATS_DROP_ORDER:
            if sum(map(len, shown.values())) <= w:
                break
            del shown[i]
        return "".join(self.term.on_color(self.STATS_BG[i])(cell) for i, cell in shown.items())

    def _status_row(self, w):
        """`Status: <left text>          <encode stats right-justified>`"""
        left = self._label("Status:") + self._status
        if self._stats is None:
            return left
        status_w = min(self.term.length(self._status), self.STATUS_MIN_W)
        right = self._stats_text(w - self.LABEL_W - status_w - 1)
        # Use visible length (term.length ignores ANSI styling codes).
        left = self.term.truncate(left, max(0, w - self.term.length(right) - 1))
        return left + self.term.rjust(right, w - self.term.length(left))

    def _overall_pct(self):
        """How much of the pass is done, including the current file. A file's
        bar starts over for its muxing, which is too short to count separately.
        """
        if self._ov_total <= 0:
            return 0.0
        return min(100.0, (self._ov_current * 100 + self._file_done) / self._ov_total)

    def _panel_rows(self, w):
        """The rows of the panel, none of them wider than `w`."""
        file_left, pass_left = self._times_left()
        elapsed = f"{self._time(self._elapsed())} elapsed"
        files = f"{self._ov_current}/{self._ov_total}"
        # The pass only has a time left once there are files in it
        overall = f"{files}, {pass_left}" if pass_left and self._pass else files
        history = f"Pass {self._pass}, {elapsed}" if self._pass else elapsed
        # What to put to the right of each bar, from the most to the least room it needs
        for details, details_w in (
            ((file_left, overall, history), self.DETAILS_W),
            ((file_left, files, f"Pass {self._pass}" if self._pass else ""), self.SHORT_DETAILS_W),
            (("", "", ""), 0),
        ):
            details = [f"  {d}" if d else "" for d in details]
            # Budget per row: LABEL_W + `[` + bar_w + `] NNN%` + 2 spaces + details_w <= w
            # `[` + `] NNN%` contributes 7 visible chars.
            details_w = max(details_w + 2 if details_w else 0, *map(len, details))
            bar_w = w - self.LABEL_W - 7 - details_w
            if bar_w >= self.BAR_MIN_W:
                break
        bar_w = max(self.BAR_MIN_W, bar_w)
        rows = [
            self._divider(w),
            self._status_row(w),
            self._label(self._file_text + ":") + self._bar(self._file_pct, bar_w) + details[0],
            self._label("Overall:") + self._bar(self._overall_pct(), bar_w) + details[1],
            self._label("History:") + self._history_bar(bar_w) + details[2],
        ]
        # A row that's too wide would wrap, and scroll or overwrite the others
        return [self.term.truncate(row, w) for row in rows]

    def _panel(self):
        sep = self.term.height - self.BOTTOM_ROWS   # 0-indexed separator row
        return "".join(self.term.move_xy(0, r) + self.term.clear_eol + s
                       for r, s in enumerate(self._panel_rows(self.term.width), start=sep))

    def _paint(self, *parts):
        """Write all of `parts` as a single update of the screen."""
        self._write(self.SYNC_START + "".join(parts) + self.SYNC_END)

    def _refresh_panel(self):
        if self._running:
            self._paint(self._panel(), self._park_cursor())

    # ---- public API ---------------------------------------------------

    def log(self, message: str, kind: LogKind = LogKind.MESSAGE):
        msg = self.term.strip_seqs(message).rstrip()
        with self._lock:
            self._save(msg)
            self._scrollback.append((msg, kind))
            if not self._running:
                # Not print(), as that could be redirected right back to us
                self._write(msg + "\n")
                return
            # Scroll the region up first (\n at the bottom row of a DECSTBM
            # region scrolls), then paint the new line onto the now-blank
            # bottom row. Doing it in this order avoids leaving a trailing
            # blank row between the newest log line and the divider.
            # The line is written in full; the terminal's autowrap (DECAWM)
            # combined with the DECSTBM scroll region handles long lines
            # natively, so copy/paste keeps them as a single line.
            bot = self._scroll_bot_row()
            self._paint(self.term.move_xy(0, bot), "\n",
                        self.term.move_xy(0, bot), self.term.clear_eol, self._style_log(msg, kind))

    def ask(self, question: str) -> str:
        self.log(question)
        self._asking = True
        try:
            return input()
        finally:
            self._asking = False

    def update_status(self, text: str):
        """Set the free-form left-side status text."""
        with self._lock:
            self._status = text
            self._refresh_panel()

    def update_encode_stats(self, progress: Progress | None, duration_ms: float = 0):
        """Set the stats on the right of the status row, or None to clear them. The time
        left is worked out from these and `duration_ms`, how long the output will be.
        """
        with self._lock:
            self._stats = progress
            self._duration_ms = duration_ms
            self._refresh_panel()

    def update_task(self, name: str, number: int, total: int):
        """Name what the file's progress bar is for, and start it from 0."""
        with self._lock:
            self._file_text = f"{name} {number}/{total}"
            self._file_pct = 0.0
            self._refresh_panel()

    def update_file_progress(self, percent: float):
        with self._lock:
            self._file_pct = max(0.0, min(100.0, percent))
            self._file_done = max(self._file_done, self._file_pct)
            self._refresh_panel()

    def update_overall_progress(self, current: int, total: int, later_ms: float = 0):
        """`later_ms` is the duration of everything to encode after the current file."""
        with self._lock:
            self._later_ms = later_ms
            self._ov_current, self._ov_total = current, total
            if current < total:
                # On to the next file, so don't count the last one's progress towards it
                self._file_pct = self._file_done = 0.0
            self._refresh_panel()

    def update_pass(self, number: int):
        """Set which attempt at filling the disc we're on, starting from 1."""
        with self._lock:
            self._pass = number
            self._refresh_panel()

    def append_history(self, percent_off: float):
        """Append a loop-iteration size error (fractional, + oversized / - undersized)."""
        with self._lock:
            self._history.append(percent_off)
            self._refresh_panel()

    def set_history(self, values):
        """Replace the History bar contents wholesale (used on project reload)."""
        with self._lock:
            self._history.clear()
            # deque(maxlen=...) will trim on extend if values exceeds capacity.
            self._history.extend(values)
            self._refresh_panel()



