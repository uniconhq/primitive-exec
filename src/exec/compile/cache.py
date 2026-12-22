"""The machine's cache of compiled programs, in the step's `/cache` folder,
under `programs/<key>/`. Only exec, as root, writes here; no box sees
`programs/`.
"""

import contextlib
import fcntl
import hashlib
import json
import os
import shutil
import stat
import sys
import tempfile
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from exec.compile.shared import LOG_LIMIT, Sources, copy_plain
from exec.shared import PrimitiveError

CACHE = Path("/cache")
TOOLCHAIN = Path("/usr/local/lib/unicon-exec/toolchain")
"""One line written when the image is built, a SHA-256 of its toolchain.
Two images that compile or assemble differently never share a compiled
program or an environment."""
PROGRAM_MODE = 0o444
RESULT_LIMIT = 8 * LOG_LIMIT
"""The most of `result.json` read back: its log, each character escaped at
worst, and three short values."""


@dataclass(frozen=True)
class Cached:
    outcome: str
    log: str
    program_sha256: str | None


def in_use() -> bool:
    return CACHE.is_dir()


def toolchain() -> str:
    try:
        return TOOLCHAIN.read_text(encoding="ascii").strip()
    except (OSError, UnicodeDecodeError) as error:
        raise PrimitiveError(
            f"the image's toolchain file {TOOLCHAIN} could not be read, so no "
            "compiled program can be cached safely"
        ) from error


def key(
    tools: str,
    language: str,
    sources: Sources,
    source: Path,
    environment: str,
    packages: list[str],
    edition: str | None,
) -> str:
    """The key of a compile. The conda `packages` asked for by name and the
    Rust `edition` are in it because the environment's fingerprint holds
    neither."""
    files = [[path, file_sha256(source / path)] for path in sources.files]
    document = {
        "toolchain": tools,
        "language": language,
        "entry": sources.entry,
        "sources": sources.sources,
        "main_class": sources.main_class,
        "files": sorted(files),
        "environment": environment,
        "packages": sorted(packages),
        "edition": edition,
    }
    text = json.dumps(document, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(1 << 20):
            digest.update(chunk)
    return digest.hexdigest()


@contextlib.contextmanager
def locked(
    key: str, *, kind: str = "programs", shared: bool = False, wait: bool = True
) -> Iterator[None]:
    """Hold the key's lock for the block: no folder whose lock is held is
    evicted, and a second step with the same source waits for the first to
    store its compile."""
    with held(lock_file(kind, key), key, shared, wait):
        yield


def lock_file(kind: str, key: str) -> Path:
    return CACHE / "locks" / f"{kind}-{key}.lock"


@contextlib.contextmanager
def store_locked() -> Iterator[None]:
    """Hold the store's lock shared while an environment is assembled: no
    store entry is freed while it is held, since one just unpacked is
    listed in no folder's `ready.json` yet."""
    with held(CACHE / "locks" / "store.lock", "the store", True, True):
        yield


@contextlib.contextmanager
def held(path: Path, what: str, shared: bool, wait: bool) -> Iterator[None]:
    """The lock holds only while its path still names the file locked, since
    the sweep removes a lock no one holds; a removed one is taken again
    under its new file."""
    while True:
        try:
            descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CREAT, 0o444)
        except OSError as error:
            raise PrimitiveError(
                f"the machine's cache lock for {what} could not be taken: "
                f"{error.strerror}"
            ) from None
        try:
            mode = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
            fcntl.flock(descriptor, mode | (0 if wait else fcntl.LOCK_NB))
            with contextlib.suppress(FileNotFoundError):
                if os.path.samestat(os.fstat(descriptor), os.lstat(path)):
                    break
        except BaseException:
            os.close(descriptor)
            raise
        os.close(descriptor)
    try:
        yield
    finally:
        os.close(descriptor)


def look_up(key: str, program: Path) -> Cached | None:
    """The compile stored under `key`, its program copied to `program`. A
    folder that does not hold what it says is removed, so the program is
    compiled and stored again. The folder's mtime is its last use, which
    eviction goes by, so a hit touches it. Called with the key's lock held."""
    folder = CACHE / "programs" / key
    try:
        found = read_result(folder / "result.json")
    except FileNotFoundError:
        return None
    except (OSError, ValueError, RecursionError) as error:
        thrown_out(key, folder, program, error)
        return None
    try:
        if found.outcome == "finished":
            copied = copy_plain(folder / "program", program)
            if copied != found.program_sha256:
                raise ValueError("the program is not the one stored")
        os.utime(folder)
    except (OSError, ValueError) as error:
        thrown_out(key, folder, program, error)
        return None
    return found


def thrown_out(key: str, folder: Path, program: Path, error: Exception) -> None:
    print(
        f"exec: the cached compile {key} is not whole ({error}); compiling again",
        flush=True,
        file=sys.stderr,
    )
    program.unlink(missing_ok=True)
    discard(folder)


def read_result(path: Path) -> Cached:
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as stream:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise ValueError("result.json is not a plain file")
        text = stream.read(RESULT_LIMIT + 1)
    if len(text) > RESULT_LIMIT:
        raise ValueError("result.json is too large")
    document = json.loads(text)
    if not isinstance(document, dict):
        raise ValueError("result.json is not an object")
    outcome, log = document.get("outcome"), document.get("log")
    sha256 = document.get("program_sha256")
    if not isinstance(log, str) or len(log) > 2 * LOG_LIMIT:
        raise ValueError("result.json has no log")
    if outcome == "finished" and isinstance(sha256, str) and len(sha256) == 64:
        return Cached(outcome, log, sha256)
    if outcome == "compile_error" and sha256 is None:
        return Cached(outcome, log, None)
    raise ValueError("result.json has no outcome exec gives")


def store(key: str, outcome: str, log: str, program: Path | None) -> None:
    """Store a compile under `key`, built in a folder of its own and renamed
    into place, so a folder under its key is whole. Called with the key's
    lock held. A store that fails leaves the step's compile as it was."""
    programs = CACHE / "programs"
    building = None
    try:
        building = Path(tempfile.mkdtemp(prefix=f"{key}.", dir=programs))
        building.chmod(0o755)
        sha256 = None
        if program is not None:
            sha256 = copy_plain(program, building / "program")
            (building / "program").chmod(PROGRAM_MODE)
        result = {
            "outcome": outcome,
            "log": log,
            "program_sha256": sha256,
            "created": int(time.time()),
        }
        (building / "result.json").write_text(
            json.dumps(result, ensure_ascii=False), encoding="utf-8"
        )
        discard(programs / key)
        building.rename(programs / key)
    except (OSError, ValueError) as error:
        print(f"exec: the compile {key} could not be cached: {error}", file=sys.stderr)
        if building is not None:
            discard(building)


def discard(path: Path) -> None:
    """Remove a file or folder exec made, its read-only folders too, if it
    can: one left behind is a miss again, or swept."""
    with contextlib.suppress(OSError):
        if path.is_dir() and not path.is_symlink():
            for parent, _, _ in path.walk():
                with contextlib.suppress(OSError):
                    parent.chmod(0o700)
            shutil.rmtree(path, ignore_errors=True)
        else:
            path.unlink()
