"""
Sends everything we print to the UI.
"""

import sys
import threading


class PrintRedirector:
    """
    Redirects stdout/stderr to the UI scrollback area.
    Implements file-like interface for compatibility.
    """

    def __init__(self, ui_manager):
        self.ui = ui_manager
        self._original_stdout = sys.stdout
        self._original_stderr = sys.stderr
        self._buffer = ""
        self._lock = threading.Lock()

    def start(self):
        """Begin redirecting stdout/stderr."""
        sys.stdout = self
        sys.stderr = self

    def stop(self):
        """Restore original stdout/stderr."""
        # Flush any remaining buffer
        self.flush()
        sys.stdout = self._original_stdout
        sys.stderr = self._original_stderr

    def write(self, text: str):
        """Capture write operations."""
        with self._lock:
            self._buffer += text

            # Process complete lines
            while '\n' in self._buffer:
                line, self._buffer = self._buffer.split('\n', 1)
                self._output_line(line)

    def flush(self):
        """Flush the buffer."""
        with self._lock:
            if self._buffer:
                self._output_line(self._buffer)
                self._buffer = ""

    def _output_line(self, line: str):
        """Send a completed line to the UI."""
        self.ui.log(line)

    def isatty(self):
        """Report as not a tty (for compatibility)."""
        return False
