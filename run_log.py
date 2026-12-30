"""Saves everything we log to a file, so it's still there after the window closes."""

import traceback
from datetime import datetime


class RunLog:
    """Adds timestamped lines to the end of a file. Use with `with`, so that it
    can also save the traceback if we crash.
    """

    def __init__(self, path):
        # A line at a time, so nothing is lost however we end
        self._file = open(path, "a", encoding="utf-8", errors="replace", buffering=1)

    def __enter__(self):
        self.write("========== Started ==========")
        return self

    def __exit__(self, exc_type, exc, tb):
        try:
            if exc is not None and not isinstance(exc, SystemExit):
                for line in "".join(traceback.format_exception(exc)).splitlines():
                    self.write(line)
            self.write("========== Ended ==========")
            self._file.close()
        except OSError:
            pass # don't hide what we were ending with
        return False

    def write(self, line: str):
        self._file.write(f"{datetime.now():%Y-%m-%d %H:%M:%S}  {line}\n")
