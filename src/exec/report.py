"""What a run came to: how it ended, what it left in its outbox, the values a
program given a manifest wrote there, and the JSON files exec writes.
"""

import json
import math
import os
import re
import shutil
from collections.abc import Mapping
from decimal import Decimal
from pathlib import Path
from stat import S_ISDIR, S_ISREG

from exec.box import Run
from exec.inputs import Declared
from exec.shared import outbox_name_ok

STDOUT = "stdout"
"""The file in a program's copied outbox that holds what it printed."""
VALUE_LIMIT = 64 * 1024
"""The most bytes one value's file may hold."""
DECIMAL = re.compile(r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?")
"""A number value, as JSON writes one: so `1e-05`, as Python prints a small
float, is one, and `nan`, `inf` and `0x10` are not."""
WHOLE = re.compile(r"-?(?:0|[1-9][0-9]*)")
ENDED = {
    "time_limit": "ran out of time",
    "memory_limit": "used more memory than allowed",
    "output_limit": "printed or left more than allowed",
    "crashed": "crashed or exited with an error",
}
"""How a run that did not finish ended, for `values_error`."""
FOLDER = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
FILE = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK


class ValuesError(Exception):
    """A value a program wrote does not hold: one sentence saying which and
    why."""


def judge(run: Run, out_of_memory: int | None) -> str:
    """How a run ended, from what isolate and the box's tmpfs say, in this
    order.

    A run the kernel killed for the box's memory is `memory_limit`, though
    isolate reads that as a signal too, and so is one that left its tmpfs no
    file or folder to give: it was stopped by what its files held, as every
    one of them takes memory. Then `TO`, isolate's for the CPU time and the
    wall clock both, is `time_limit`. Then output over its limit is
    `output_limit`, before the signal, since a run that printed on died of
    `SIGPIPE` when exec stopped reading. A runtime that ends with its
    language's `out_of_memory` return code ran out of its heap,
    `memory_limit`, as a jar does with code 3 and Node by `SIGABRT`. Any
    other signal or failure is `crashed`, and a clean exit `finished`.
    """
    if run.out_of_memory or run.no_inodes:
        return "memory_limit"
    if run.status == "TO":
        return "time_limit"
    if run.over_output:
        return "output_limit"
    if out_of_memory is not None and run.returncode == out_of_memory:
        return "memory_limit"
    if run.status in ("RE", "SG") or run.returncode != 0:
        return "crashed"
    return "finished"


def values(
    ended: str,
    outbox: Path,
    manifest: dict[str, Declared],
    stopper: str | None = None,
) -> dict[str, object]:
    """What a program given `manifest` gives of its values: those it wrote
    in `outbox` when it finished, or else `values_error` saying why none
    were read, naming `stopper`, the program whose end stopped it, if
    one did."""
    why = f"was stopped when {stopper} ended" if stopper else ENDED.get(ended)
    if why is not None:
        return {"values_error": f"it did not finish but {why}"}
    try:
        return read_values(outbox, manifest)
    except ValuesError as fault:
        return {"values_error": str(fault)}


def read_values(outbox: Path, manifest: dict[str, Declared]) -> dict[str, object]:
    """Each value `manifest` declares, read from the file of its name at the
    top of `outbox`, raising `ValuesError` when one does not hold: missing
    and not optional, not a plain file, over `VALUE_LIMIT`, a number that is
    not a finite decimal or lies outside its bounds, a text that is not
    UTF-8 or holds a NUL, or an outcome that is not one of its words.

    Nothing is read through a link: the box's user owns `/box` and could put
    one in the outbox's place, so it is opened without following one, and
    each file through it."""
    try:
        directory = os.open(outbox, FOLDER)
    except OSError as error:
        raise ValuesError(f"its outbox could not be opened: {error.strerror}") from None
    try:
        found: dict[str, object] = {}
        for name, port in manifest.items():
            content = value_file(directory, name)
            if content is None:
                if not port.optional:
                    raise ValuesError(f"its {name} is missing")
            elif port.kind == "text":
                found[name] = value_text(name, content)
            elif port.kind == "outcome":
                found[name] = value_outcome(name, content, port)
            else:
                found[name] = value_number(name, content, port)
        return found
    finally:
        os.close(directory)


def value_file(directory: int, name: str) -> bytes | None:
    """The file `name` in the outbox open on `directory`, none when there is
    none."""
    try:
        descriptor = os.open(name, FILE, dir_fd=directory)
    except FileNotFoundError:
        return None
    except OSError:
        raise ValuesError(f"its {name} is not a plain file") from None
    try:
        if not S_ISREG(os.fstat(descriptor).st_mode):
            raise ValuesError(f"its {name} is not a plain file")
        content = read_capped(descriptor, VALUE_LIMIT + 1)
    finally:
        os.close(descriptor)
    if len(content) > VALUE_LIMIT:
        raise ValuesError(f"its {name} is over {VALUE_LIMIT // 1024} KB")
    return content


def read_capped(descriptor: int, limit: int) -> bytes:
    """Up to `limit` bytes of an open file, read to its end or the limit."""
    chunks: list[bytes] = []
    read = 0
    while read < limit:
        chunk = os.read(descriptor, limit - read)
        if not chunk:
            break
        chunks.append(chunk)
        read += len(chunk)
    return b"".join(chunks)


def value_text(name: str, content: bytes) -> str:
    """One text value: UTF-8 with no NUL, which no text the forge keeps may
    hold, its trailing newlines left off, as `echo` and `print` add one."""
    try:
        text = content.decode("utf-8")
    except UnicodeDecodeError:
        raise ValuesError(f"its {name} is not UTF-8 text") from None
    if "\0" in text:
        raise ValuesError(f"its {name} holds a NUL character")
    return text.rstrip("\n")


def value_outcome(name: str, content: bytes, port: Declared) -> str:
    """One outcome value: a text that is one of the words it lists."""
    word = value_text(name, content)
    if word not in port.outcomes:
        raise ValuesError(
            f"its {name} is {shown_bytes(word.encode())}, not one of "
            f"{', '.join(port.outcomes)}"
        )
    return word


def value_number(name: str, content: bytes, port: Declared) -> int | float:
    """One number value: a decimal as JSON writes one, with spaces and
    newlines around it, finite as a double and within the declared bounds,
    compared as the decimal written. A whole number is given as one.
    """
    text = content.strip()
    if not DECIMAL.fullmatch(text.decode("ascii", "replace")):
        raise ValuesError(f"its {name} is {shown_bytes(text)}, not a decimal number")
    try:
        value = Decimal(text.decode("ascii"))
        finite = math.isfinite(float(value))
    except ArithmeticError:
        finite = False
    if not finite:
        raise ValuesError(f"its {name} is {shown_bytes(text)}, not a finite number")
    if port.at_least is not None and value < port.at_least:
        raise ValuesError(f"its {name} is {value}, below its least, {port.at_least}")
    if port.at_most is not None and value > port.at_most:
        raise ValuesError(f"its {name} is {value}, above its most, {port.at_most}")
    return int(value) if WHOLE.fullmatch(text.decode("ascii")) else float(value)


def shown_bytes(content: bytes) -> str:
    """What a run wrote, for an error staff read: quoted, and cut short."""
    text = content[:24].decode("utf-8", "replace")
    return repr(text + "...") if len(content) > 24 else repr(text)


def copy_outbox(outbox: Path, target: Path, room: int, files: int) -> bool:
    """Copy into `target` every plain file and folder the program left in
    `outbox`, its box's processes all gone, and say whether it fit: `room`
    bytes and `files` files and folders, each under a name an upload may
    take (`outbox_name_ok`). What does not fit is not copied at all. A
    `stdout` at its top is left out, as what the program printed takes its
    place, and so are links, FIFOs and other special files.

    Nothing is read through a link: the outbox is opened without following
    one, as `read_values` opens it, and everything in it through its
    folder's descriptor. An outbox put out of reach that way is empty.
    """
    try:
        top = os.open(outbox, FOLDER)
    except OSError:
        return True
    pending = [(top, target)]
    entries = 0
    fits = True
    try:
        while pending and fits:
            directory, into = pending.pop()
            try:
                for name, found in listed(directory, into == target):
                    entries += 1
                    if S_ISREG(found.st_mode):
                        room -= found.st_size
                    fits = entries <= files and room >= 0 and outbox_name_ok(name)
                    if not fits:
                        break
                    if S_ISREG(found.st_mode):
                        copy_file(directory, name, into / name)
                    else:
                        (into / name).mkdir()
                        inner = os.open(name, FOLDER, dir_fd=directory)
                        pending.append((inner, into / name))
            finally:
                os.close(directory)
    finally:
        for directory, _ in pending:
            os.close(directory)
    if fits:
        return True
    for path in target.iterdir():
        if path.is_dir():
            shutil.rmtree(path)
        elif path.name != STDOUT:
            path.unlink()
    return False


def listed(directory: int, top: bool) -> list[tuple[str, os.stat_result]]:
    """The plain files and folders in the folder open on `directory`, in
    name order, but a `stdout` at the `top`."""
    with os.scandir(directory) as listing:
        names = sorted(entry.name for entry in listing)
    found = []
    for name in names:
        if top and name == STDOUT:
            continue
        status = os.stat(name, dir_fd=directory, follow_symlinks=False)
        if S_ISREG(status.st_mode) or S_ISDIR(status.st_mode):
            found.append((name, status))
    return found


def copy_file(directory: int, name: str, copy: Path) -> None:
    """Copy the file `name` of the folder open on `directory` to `copy`."""
    descriptor = os.open(name, FILE, dir_fd=directory)
    with os.fdopen(descriptor, "rb") as source, copy.open("xb") as stream:
        shutil.copyfileobj(source, stream)


def write_json(path: Path, document: Mapping[str, object]) -> None:
    """Write a JSON file whole: to a temporary name first, then renamed. The
    temporary file is made afresh, never opened through a link a run left.
    """
    partial = path.with_name(path.name + ".partial")
    partial.unlink(missing_ok=True)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    with os.fdopen(os.open(partial, flags, 0o644), "w", encoding="utf-8") as stream:
        stream.write(json.dumps(document, ensure_ascii=False))
    partial.replace(path)
