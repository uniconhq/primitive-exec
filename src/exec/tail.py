"""What exec keeps of a program's standard error: the end of it, as text."""

import os
import re
import threading
import time

KEPT = 4096
"""The most bytes kept. The error a program ends with is the last it writes,
and the backend keeps the text of every run."""
PIPE = 64 * 1024
"""What a pipe holds before a write to it waits."""
SHORTEST_PAUSE = 0.00001
LONGEST_PAUSE = 0.001
SPLIT = re.compile(rb"\A[\x80-\xbf]{1,3}")
"""What is left at the start of a UTF-8 character a cut went through."""
CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")
"""Every control character but a tab and a line feed."""


class Tail:
    """The end of what is written to the pipe `source`, read to its end in a
    thread of its own, so a program that writes without end fills nothing."""

    def __init__(self, source: int) -> None:
        self._source = source
        self._end = b""
        self._size = 0
        self._reader = threading.Thread(target=self._read, daemon=True)
        self._reader.start()

    def _read(self) -> None:
        """A write that wakes a waiting reader costs its program several times
        one that does not, so between reads this one pauses while the pipe
        fills: for less the fuller it finds it, and never when it is full."""
        buffer = bytearray(PIPE)
        pause = LONGEST_PAUSE
        with os.fdopen(self._source, "rb", buffering=0) as source:
            while size := source.readinto(buffer):
                self._size += size
                self._end = (self._end + buffer[max(0, size - KEPT) : size])[-KEPT:]
                if size > PIPE // 2:
                    pause = max(pause / 2, SHORTEST_PAUSE)
                else:
                    pause = min(pause * 2, LONGEST_PAUSE)
                if size < PIPE:
                    time.sleep(pause)

    def text(self) -> str:
        """Once nothing has the pipe open for writing: what was kept, saying
        so when its start was cut. Bytes that are not UTF-8 and control
        characters, which a page or a terminal may not show, are U+FFFD."""
        self._reader.join()
        end = self._end if self._size == len(self._end) else SPLIT.sub(b"", self._end)
        text = end.decode("utf-8", "replace").replace("\r\n", "\n").replace("\r", "\n")
        text = CONTROL.sub("\N{REPLACEMENT CHARACTER}", text)
        if left_out := self._size - len(end):
            return f"[the start was cut: {left_out} bytes left out]\n{text}"
        return text
