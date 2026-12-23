"""Work in a child process, whose memory is its own."""

import os
import pickle
import resource
from collections.abc import Callable


class ChildError(Exception):
    """How a child ended that did not say what its work came to."""


def apart[Result](work: Callable[[], Result], memory_kb: int | None = None) -> Result:
    """What `work` returns, done in a forked child process: the memory it
    takes is freed as the child exits, where exec's own process would keep
    most of it, and `memory_kb` is the most it may take. What it raises is
    raised here, its cause kept when that is an `OSError`, which says whether
    the disk was full."""
    reading, writing = os.pipe()
    child = os.fork()
    if child == 0:
        ended = 1
        try:
            os.close(reading)
            done = outcome(work, memory_kb)
            with os.fdopen(writing, "wb") as said:
                pickle.dump(done, said)
            ended = 0
        finally:
            os._exit(ended)
    os.close(writing)
    with os.fdopen(reading, "rb") as said:
        answer = said.read()
    _, status = os.waitpid(child, 0)
    code = os.waitstatus_to_exitcode(status)
    if code != 0:
        raise ChildError(
            f"was killed by signal {-code}" if code < 0 else f"exited with code {code}"
        )
    told: tuple[Result, Exception | None, OSError | None] = pickle.loads(answer)
    result, error, cause = told
    if error is not None:
        raise error from cause
    return result


def outcome[Result](
    work: Callable[[], Result], memory_kb: int | None
) -> tuple[Result | None, Exception | None, OSError | None]:
    """What `work` returned, or what it raised and why. The traceback is
    dropped, and with it what the work still held of its memory."""
    try:
        if memory_kb is not None:
            resource.setrlimit(resource.RLIMIT_DATA, (memory_kb * 1024,) * 2)
        return work(), None, None
    except Exception as error:  # noqa: BLE001 it is raised again in exec's own process
        cause = error.__cause__ if isinstance(error.__cause__, OSError) else None
        return None, error.with_traceback(None), cause
