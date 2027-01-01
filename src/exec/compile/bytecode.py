"""The bytecode of a task's Python packages, compiled once as its toolchain is
assembled. A wheel brings none, and a run sees `/env` read-only, so every run
would compile what it imports again, on its own clock."""

import time
from collections.abc import Iterator
from pathlib import Path, PurePosixPath

from exec.box import Command, Limits, Shown, fresh_box
from exec.compile.shared import BINARY_LIMIT, copy_plain, plain_files, plain_folder

BOX = 0
MEMORY_KB = 128 * 1024
"""What every language's compile box has at least."""
SHARE = 8 * 1024 * 1024
"""The most bytes of sources one box compiles, whose bytecode, about as
large, its memory holds too."""
COMPILEALL = (
    "import compileall, sys; sys.pycache_prefix = '/box/out'; compileall.main()"
)
"""`compileall`, writing in the box what it would write beside each source."""


def write_bytecode(folder: Path, site: PurePosixPath, deadline: float) -> None:
    """Write the bytecode that the packages in `folder`'s `site` lack. The
    task's own Python compiles them, in a box, since a package may replace any
    part of it. Of what the box leaves, exec takes the bytecode of the sources
    it asked for alone, into `folder`, which no other toolchain's box sees. A
    source it cannot compile, or has no memory for, or no time before the
    `deadline`, is left to the runs, as all would be without this."""
    if not (folder / "bin/python3").exists():
        return
    tag = site.parent.name.replace("python", "cpython-").replace(".", "")
    for sources in shares(folder, site, tag):
        left = deadline - time.monotonic()
        if left <= 0:
            return
        with fresh_box(BOX, MEMORY_KB) as box:
            listed = "".join(f"/env/{source}\n" for source in sources)
            (box.folder / "sources").write_text(listed, encoding="utf-8")
            out = box.folder / "out"
            out.mkdir()
            out.chmod(0o1777)
            program = box.start(compile_command(folder, left), "the packages' compile")
            with program.stdout as said:
                while said.read(1 << 16):
                    pass
            program.wait()
            made = dict(plain_files(out / "env")) if plain_folder(out) else {}
            compiled = {
                bytecode(source, tag): made.get(str(bytecode(source, tag, "")))
                for source in sources
            }
            if not taken(folder, compiled, deadline):
                return


def taken(
    folder: Path, compiled: dict[PurePosixPath, Path | None], deadline: float
) -> bool:
    """Copy into `folder` the bytecode one box made, each file whole or not at
    all, up to the `deadline` and to what the box had memory for. A file with
    holes takes none there, and its full size here."""
    left = MEMORY_KB * 1024
    for target, source in compiled.items():
        if source is None:
            continue
        left -= source.stat().st_size
        if left < 0 or time.monotonic() > deadline:
            return False
        (folder / target).parent.mkdir(exist_ok=True)
        copy_plain(source, folder / target)
    return True


def compile_command(folder: Path, seconds: float) -> Command:
    """Python names a source in its bytecode by hash, not by time, so the same
    packages give the same files on every machine."""
    return Command(
        run=[
            *("/env/bin/python3", "-I", "-S", "-B", "-c", COMPILEALL),
            *("-qq", "--invalidation-mode", "unchecked-hash", "-i", "/box/sources"),
        ],
        env={},
        limits=Limits(
            cpu=seconds,
            wall=seconds,
            memory_kb=MEMORY_KB,
            processes=1,
            file_kb=BINARY_LIMIT // 1024,
        ),
        start_in="/box",
        shown=(Shown("/env", folder, runs=True),),
        one_log=True,
    )


def bytecode(
    source: PurePosixPath, tag: str, within: str = "__pycache__"
) -> PurePosixPath:
    return source.parent / within / f"{source.stem}.{tag}.pyc"


def shares(
    folder: Path, site: PurePosixPath, tag: str
) -> Iterator[list[PurePosixPath]]:
    """The sources in `site` with no bytecode, as paths in `folder`, in lists
    of at most `SHARE` bytes. A folder whose `__pycache__` is a link is passed
    over, and so is a name of more than one line."""
    share: list[PurePosixPath] = []
    size = 0
    for name, path in plain_files(folder / site):
        source = site / name
        target = folder / bytecode(source, tag)
        if (
            not name.endswith(".py")
            or not name.isprintable()
            or target.exists(follow_symlinks=False)
            or (
                target.parent.exists(follow_symlinks=False)
                and not plain_folder(target.parent)
            )
        ):
            continue
        size += path.stat().st_size
        if share and size > SHARE:
            yield share
            share, size = [], path.stat().st_size
        share.append(source)
    if share:
        yield share
