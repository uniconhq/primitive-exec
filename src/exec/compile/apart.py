"""Work in a child process, whose memory is its own."""

import os
import pickle
import resource
import signal
from collections.abc import Callable


class ChildError(Exception):
    """How a child ended that did not say what its work came to."""


class OutOfTimeError(Exception):
    """The work took longer than it may."""


def apart[Result](
    work: Callable[[], Result],
    memory_kb: int | None = None,
    seconds: int | None = None,
) -> Result:
    """What `work` returns, done in a forked child process: the memory it
    takes is freed as the child exits, where exec's own process would keep
    most of it, `memory_kb` is the most it may take, and after `seconds` it is
    stopped wherever it is, which raises `OutOfTimeError`. What it raises is
    raised here, and when its cause is an `OSError`, that error's number and
    text are kept as the cause, which say whether the disk was full."""
    reading, writing = os.pipe()
    child = os.fork()
    if child == 0:
        ended = 1
        try:
            os.close(reading)
            done = outcome(work, memory_kb, seconds)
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


def stop(*_: object) -> None:
    raise OutOfTimeError


def outcome[Result](
    work: Callable[[], Result], memory_kb: int | None, seconds: int | None
) -> tuple[Result | None, Exception | None, OSError | None]:
    """What `work` returned, or what it raised and why. The traceback is
    dropped, and with it what the work still held of its memory. The cause is
    a new plain `OSError`, since the one raised can hold what cannot be
    pickled, as an `HTTPError` holds its open connection."""
    try:
        if memory_kb is not None:
            resource.setrlimit(resource.RLIMIT_DATA, (memory_kb * 1024,) * 2)
        if seconds is not None:
            signal.signal(signal.SIGALRM, stop)
            signal.alarm(seconds)
        done = work()
        signal.alarm(0)
        return done, None, None
    except Exception as error:  # noqa: BLE001 it is raised again in exec's own process
        cause = None
        if isinstance(error.__cause__, OSError):
            cause = OSError(error.__cause__.errno, error.__cause__.strerror)
        return None, error.with_traceback(None), cause
