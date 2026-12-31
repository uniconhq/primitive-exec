"""What exec keeps of a program's standard error: its start and its end, as text."""

import os
import re
import threading
import time

KEPT = 4096
"""The most bytes kept, since the backend keeps the text of every run."""
START = 1024
"""How many of them are of the start when not all fit, and the rest of the end:
Java, C# and Node name an error before its trace, Python and Ruby after it."""
NEAR = 256
"""How far from where it would fall a cut may move to the end of a line."""
PIPE = 64 * 1024
"""What a pipe holds before a write to it waits."""
PAUSE = 0.0001
"""Seconds between two reads of a pipe that is not full."""
BEGUN = re.compile(
    rb"(?:[\xc2-\xdf]|[\xe0-\xef][\x80-\xbf]?|[\xf0-\xf4][\x80-\xbf]{0,2})\Z"
)
"""The first bytes of a UTF-8 character a cut went through."""
ENDED = re.compile(rb"\A[\x80-\xbf]{1,3}")
"""The last bytes of one."""
CONTROL = re.compile(
    "[\x00-\x08\x0b-\x1f\x7f-\x9f\N{LEFT-TO-RIGHT EMBEDDING}-\N{RIGHT-TO-LEFT OVERRIDE}"
    "\N{LEFT-TO-RIGHT ISOLATE}-\N{POP DIRECTIONAL ISOLATE}]"
)
"""Every control character but a tab and a line feed, and those that change the
direction text is shown in, so none is shown in another order than written."""


class Excerpt:
    """The start and the end of what is written to the pipe `source`, read
    until it closes in a thread of its own, so a program that writes without
    end fills nothing."""

    def __init__(self, source: int) -> None:
        self._source = source
        self._start = b""
        self._end = b""
        self._size = 0
        self._reader = threading.Thread(target=self._read, daemon=True)
        self._reader.start()

    def _read(self) -> None:
        """A write that wakes a waiting reader costs its program several times
        one that does not, so between reads this one pauses while the pipe
        fills, unless it was full."""
        buffer = bytearray(PIPE)
        with os.fdopen(self._source, "rb", buffering=0) as source:
            while size := source.readinto(buffer):
                self._size += size
                if room := START - len(self._start):
                    self._start += buffer[: min(size, room)]
                self._end = (self._end + buffer[max(0, size - KEPT) : size])[-KEPT:]
                if size < PIPE:
                    time.sleep(PAUSE)

    def text(self) -> str:
        """Once nothing has the pipe open for writing: all of it, or its start
        and its end with a line between that says how much is left out."""
        self._reader.join()
        if self._size <= KEPT:
            return readable(self._end)
        start, end = start_of(self._start), end_of(self._end[START:])
        said = f"[{self._size - len(start) - len(end)} bytes left out]\n"
        before = readable(start)
        return before + ("" if before.endswith("\n") else "\n") + said + readable(end)


def start_of(kept: bytes) -> bytes:
    """`kept` up to the last end of a line, or of a character when none is near."""
    line = kept.rfind(b"\n", len(kept) - NEAR) + 1
    return kept[:line] if line else BEGUN.sub(b"", kept)


def end_of(kept: bytes) -> bytes:
    """`kept` from the first start of a line, or of a character when none is near."""
    line = kept.find(b"\n", 0, NEAR) + 1
    return kept[line:] if line else ENDED.sub(b"", kept)


def readable(written: bytes) -> str:
    """Bytes that are not UTF-8 and control characters, which a page or a
    terminal may not show, are U+FFFD."""
    text = written.decode("utf-8", "replace").replace("\r\n", "\n").replace("\r", "\n")
    return CONTROL.sub("\N{REPLACEMENT CHARACTER}", text)
