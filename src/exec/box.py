"""isolate and the step: setting the step container up for boxes, making
each box fresh, and the isolate command line a program runs by."""

import contextlib
import ctypes
import math
import mmap
import os
import re
import resource
import subprocess
import sys
import tempfile
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path

from exec.compile.recipes import Recipe
from exec.inputs import Entry
from exec.shared import RUN_PATH, PrimitiveError, form

DATA_MODE = 0o444
DATA = "/data"
OUTBOX = "out"
"""The folder in each box, `/box/out`, where a program leaves what it gives
back."""
ISOLATE = "/usr/local/bin/isolate"
LAUNCHER = "/usr/local/bin/box-launch"
"""The image's box launcher, from `src/box-launch.c`, which every program
starts through: its seccomp filter refuses the calls that reach kernel
objects boxes share."""
LAUNCHER_CHECK_KB = 64 * 1024
"""The memory, and the tmpfs, of the box the launcher's self-test runs in."""
ISOLATE_CONFIG = Path("/usr/local/etc/isolate")
"""Where the image's isolate reads its configuration, fixed when it is built.
exec writes it at the step's start, with the step's own box users."""
BOX_ROOT = Path("/var/local/lib/isolate")
LOCK_ROOT = Path("/run/isolate/locks")
CGROUP = Path("/sys/fs/cgroup")
"""The step container's cgroup, the root of its own cgroup namespace: a
privileged container on cgroup v2 sees its own cgroup there, writable."""
STEP_CGROUP = CGROUP / "step"
"""Everything the step runs, capped together at the memory the planner
gave the step. The container's own cgroup is the namespace's root, whose
limits only the machine sets."""
MAIN_CGROUP = STEP_CGROUP / "main"
BOX_CGROUPS = STEP_CGROUP / "isolate"
CONTAINER_MEMORY = CGROUP / "memory.max"
STEP_MEMORY_VARIABLE = "UNICON_STEP_MEMORY_MB"
CONTROLLERS = "+cpu +memory"
DEV = Path("/dev")
BOX_DEV = Path("/run/boxdev")
"""The `/dev` every box gets in place of the container's, which in a
privileged container holds the machine's devices, its disks among them."""
BOX_DEVICES = ("null", "zero", "random", "urandom")
GPU_BOX_DEV = Path("/run/boxdev-gpu")
"""The `/dev` of a box whose program uses a GPU: `BOX_DEV`'s devices and
the GPUs' own."""
GPU_DEVICES = re.compile(r"nvidiactl|nvidia-uvm|nvidia[0-9]+")
"""NVIDIA's devices CUDA needs: the control device, unified memory and each
GPU. Not `nvidia-uvm-tools` (profiling), `nvidia-modeset` (display) or
`nvidia-caps` (MIG)."""
GPU_SHIM = Path("/usr/local/lib/unicon-gpu-shim.so")
"""The image's library from `src/gpu-shim.c`, preloaded into every program
that uses a GPU: CUDA names its threads by writing /proc/self/task/<tid>/comm,
which a box's read-only /proc refuses, and then fails to start; the shim
sends that one write to /dev/null."""
GPU_SCRIPT = Path(__file__).with_name("gpu.py")
WIPE_CGROUP = CGROUP / "wipe"
"""Where the wipe runs, beside the step's cgroup, so the memory its CUDA
context takes is not the step's."""
USR = Path("/usr")
"""The image's own files, which isolate binds into every box."""
DATA_CGROUP = CGROUP / "data"
"""Where exec reads ahead the files its boxes see, beside the step's cgroup,
so the step's cap never drops a file's pages before a box reads them.
They are clean page cache, which the kernel takes back when the machine
needs the memory."""
BOX_LINKS = {
    "fd": "/proc/self/fd",
    "stdin": "/proc/self/fd/0",
    "stdout": "/proc/self/fd/1",
    "stderr": "/proc/self/fd/2",
}
BOX_USERS_VARIABLE = "UNICON_BOX_USERS"
BOX_USERS = re.compile(r"([0-9]{1,9})-([0-9]{1,9})")
FIRST_BOX_USER = 10_000
LAST_BOX_USER = 65_000
"""The range every step's box users lie in: above the image's system users
and below `nobody`, and inside the 65,536 IDs a rootless Docker's user maps."""
UID_MAP = Path("/proc/self/uid_map")
ROOT_DOCKER = ["0", "0", "4294967295"]
"""The first line of `/proc/self/uid_map` under root Docker: every user ID
maps to itself."""
DEV_ROOT_DOCKER_VARIABLE = "UNICON_DEV_ROOT_DOCKER"
"""Set to `1` by a development stack alone, so exec runs under root Docker."""
BOX_INODES = 60_000
"""The most files and folders a box's tmpfs holds. Removing them takes
several times what making them did, on no run's clock, so a run that fills
them is stopped for its memory, which every entry in a tmpfs takes."""
BOX_ERROR_LIMIT = 4096
ISOLATE_STACK = 256 * 1024 * 1024
ISOLATE_OPEN_FILES = BOX_INODES + 1024
"""The stack and open files isolate needs: after a run it gives the box's
tree back to root by recursing into it with a folder open at each level,
and a run may nest folders as deep as the box's inode cap. A tree of about
100,000 folders took more than an 8 MB stack. The open-file count, the cap
plus a margin, stays under 65,536, the hard limit a container is given
where Docker sets none."""
BOX_FOLDERS = ("tmp", "shm")
"""The folders on the box's tmpfs that are the run's `/tmp` and `/dev/shm`,
so they share its size and inode cap: isolate's own tmpfs for them takes
no size or inode options, and held over a million files."""

MS_NOSUID = 2
MS_NODEV = 4
MS_BIND = 4096
MADV_POPULATE_READ = 22


@dataclass(frozen=True)
class Run:
    """What one program did, as isolate's meta file and the box's tmpfs tell
    it.

    `status` is isolate's: empty when the program exited 0, `RE` for another
    exit code, `SG` for a signal, `TO` for a time limit. `returncode` is the
    exit code, or minus the signal that killed it. `interrupted` says
    isolate stopped the box because exec asked, and `wall_clock` that the
    wall clock stopped it, which only the several-programs form tells.
    """

    status: str
    returncode: int
    cpu_seconds: float
    memory_kb: int
    over_output: bool = False
    out_of_memory: bool = False
    no_inodes: bool = False
    interrupted: bool = False
    wall_clock: bool = False
    wall_seconds: float = 0.0


def room_kb() -> int:
    """What the step needs of its memory beside the boxes and the copies:
    the base memory `primitive.yaml` gives a step. A language's install
    runs in a child process that has ended before the first box."""
    return int(form("build")["limits"]["memory_mb"]) * 1024


def box_size_kb(entry: Entry, program_kb: int, own: Recipe) -> int:
    """The size of a program's box tmpfs: its box's memory, which holds what
    the program writes there before the size does, as every page it writes
    is charged to the box's memory, plus the program, which is charged to
    exec's. Its data is bound, not copied, so takes none."""
    return entry.memory_limit_kb + own.headroom_kb + program_kb


def check_memory(needed_kb: int, memory_kb: int, run: str) -> None:
    """Refuse run `run`, before any program of the batch runs, when its
    boxes do not fit the step's memory. The limit would otherwise kill
    first: a program, which isolate reads as the box's own kill, a
    `memory_limit` that was not the program's, or the step itself, which
    then writes no outputs at all."""
    held_kb = held_memory_kb(memory_kb)
    if needed_kb + room_kb() > held_kb:
        raise PrimitiveError(
            f"the run {run} needs {math.ceil(needed_kb / 1024)} MB for its "
            "memory limits and the programs copied in beside them, and the "
            f"step's {held_kb // 1024} MB leaves "
            f"{max(0, held_kb - room_kb()) // 1024} MB for them"
        )


def held_memory_kb(memory_kb: int) -> int:
    with contextlib.suppress(FileNotFoundError):
        text = CONTAINER_MEMORY.read_text().strip()
        if text != "max":
            return min(memory_kb, int(text) // 1024)
    return memory_kb


def stage_data(folder: Path, data: dict[str, Path]) -> Path:
    """Hard-link each data file into `folder` on the step's disk, for
    isolate to bind read-only as the box's `/data`, so a large file takes
    none of the box's memory. Each file is made read-only by its mode too,
    as the run reads it by its own mode and owner.
    """
    folder.mkdir(parents=True)
    for name, source in data.items():
        if source.is_dir():
            link_tree(source, folder / name)
        else:
            link_file(source, folder / name)
    folder.chmod(0o555)
    return folder


def link_tree(source: Path, placed: Path) -> None:
    """Only plain files and folders are taken, never a link."""
    placed.mkdir()
    with os.scandir(source) as listing:
        for entry in listing:
            if entry.is_dir(follow_symlinks=False):
                link_tree(Path(entry.path), placed / entry.name)
            elif entry.is_file(follow_symlinks=False):
                link_file(Path(entry.path), placed / entry.name)
    placed.chmod(0o555)


def link_file(source: Path, placed: Path) -> None:
    os.link(source, placed)
    placed.chmod(DATA_MODE)


def read_ahead(sources: Iterable[Path]) -> None:
    """Read each file and folder before the box that reads it starts, so its
    page cache is charged to `DATA_CGROUP` and not to the box: a page is
    charged to the cgroup of the process that first reads it."""
    pid = str(os.getpid())
    (DATA_CGROUP / "cgroup.procs").write_text(pid)
    try:
        read_files(sources)
    finally:
        (MAIN_CGROUP / "cgroup.procs").write_text(pid)


def read_files(sources: Iterable[Path]) -> None:
    """Read each file through a mapping: the kernel puts the pages a mapping
    brings in among those it takes back last, and the pages `read` brings in
    among the first, so on a machine whose memory is full of older files it
    may take them back before the box starts."""
    for source in sources:
        if source.is_dir(follow_symlinks=False):
            with os.scandir(source) as listing:
                read_files(Path(entry.path) for entry in listing)
        elif source.is_file(follow_symlinks=False) and source.stat().st_size > 0:
            with (
                source.open("rb") as file,
                mmap.mmap(file.fileno(), 0, prot=mmap.PROT_READ) as mapped,
            ):
                mapped.madvise(MADV_POPULATE_READ)


def give_back(group: Path) -> None:
    """Have the kernel drop what the cgroup `group` brought into memory, the
    pages of files it read and the names it looked up, which would outlive a
    box for a later one to find. The kernel answers EAGAIN when it could not
    drop everything the group holds, once it has dropped all of that kind."""
    reclaim = os.open(group / "memory.reclaim", os.O_WRONLY)
    try:
        with contextlib.suppress(BlockingIOError):
            os.write(reclaim, (group / "memory.current").read_bytes())
    finally:
        os.close(reclaim)


def data_binding(folder: Path) -> str:
    return f"--dir={DATA.lstrip('/')}={folder}:noexec"


@dataclass(frozen=True)
class Limits:
    """What isolate holds a box to. `time` is CPU seconds over all its
    processes, None for no CPU limit."""

    time: float | None
    wall: float
    memory_kb: int
    processes: int


def isolate_command(
    number: int,
    meta: Path,
    entry: Entry,
    more: list[str],
    run: list[str],
    own: Recipe,
) -> list[str]:
    """The isolate command line that runs `run` under the entry's limits;
    its box's memory adds the recipe's headroom, for the runtime's own. A
    program that uses a GPU preloads `GPU_SHIM` first, so CUDA starts under
    the box's read-only `/proc`."""
    env = {"PATH": RUN_PATH, "HOME": "/box/run", "TMPDIR": "/box/run"}
    env["LANG"] = "C.UTF-8"
    env |= own.run_env
    memory_kb = entry.memory_limit_kb + own.headroom_kb
    limits = Limits(entry.cpu_limit, entry.wall_limit, memory_kb, own.processes)
    options = [*more, *own.box, "--chdir=/box/run", "--stderr=/dev/null"]
    dev = GPU_BOX_DEV if entry.gpus else BOX_DEV
    if entry.gpus:
        preloaded = env.get("LD_PRELOAD")
        env["LD_PRELOAD"] = f"{GPU_SHIM} {preloaded}" if preloaded else str(GPU_SHIM)
    return box_command(number, meta, limits, env, options, run, dev)


def box_command(
    number: int,
    meta: Path,
    limits: Limits,
    env: dict[str, str],
    options: list[str],
    run: list[str],
    dev: Path = BOX_DEV,
) -> list[str]:
    """The isolate command line that runs `run` in box `number`, with `dev`
    as its `/dev`. The program starts through `LAUNCHER`, which runs it once
    its filter is on.
    """
    box = BOX_ROOT / str(number) / "box"
    return [
        ISOLATE,
        "--cg",
        f"--box-id={number}",
        "--silent",
        f"--meta={meta}",
        *([f"--time={limits.time}"] if limits.time is not None else []),
        f"--wall-time={limits.wall}",
        f"--cg-mem={limits.memory_kb}",
        f"--stack={limits.memory_kb}",
        f"--processes={limits.processes}",
        f"--dir=tmp={box / 'tmp'}:rw",
        f"--dir=dev={dev}:dev",
        f"--dir=dev/shm={box / 'shm'}:rw",
        *options,
        *(f"--env={name}={value}" for name, value in env.items()),
        "--run",
        "--",
        LAUNCHER,
        *run,
    ]


def isolate_said(code: int, said: str | bytes) -> str:
    if isinstance(said, bytes):
        said = said[:BOX_ERROR_LIMIT].decode("utf-8", "replace")
    said = said.strip()
    if said:
        return said
    if code < 0:
        return f"it was killed by signal {-code} and said nothing"
    return f"it exited with code {code} and said nothing"


def check_isolate(code: int, found: dict[str, str], errors: Path, what: str) -> None:
    """Refuse the step when isolate itself failed to run `what`."""
    if code not in (0, 1) or found.get("status") == "XX":
        said = found.get("message") or errors.read_bytes()
        raise PrimitiveError(
            f"isolate could not run {what}: {isolate_said(code, said)}"
        )


def read_meta(path: Path) -> dict[str, str]:
    """isolate's meta file; empty where isolate wrote none, as when it failed
    before the run."""
    try:
        lines = path.read_text().splitlines()
    except FileNotFoundError:
        return {}
    return dict(line.partition(":")[::2] for line in lines if ":" in line)


def exit_code(found: dict[str, str], otherwise: int) -> int:
    if "exitcode" in found:
        return int(found["exitcode"])
    if "exitsig" in found:
        return -int(found["exitsig"])
    return otherwise


def quietly(cleanup: Callable[[], None]) -> None:
    """Run `cleanup` while an error that ends the batch is on its way out: an
    error of its own goes to standard error, so it does not hide the first.
    The container goes with the batch, so what it could not undo stays with
    no later run."""
    try:
        cleanup()
    except (OSError, PrimitiveError) as error:
        print(f"exec: cleaning up after the error failed too: {error}", file=sys.stderr)


def box_users() -> range:
    """The step's box users, from `UNICON_BOX_USERS`, which whoever starts
    the step sets: users no other step that can run at the same time on
    the machine has, and no container's user."""
    text = os.environ.get(BOX_USERS_VARIABLE)
    if text is None:
        raise PrimitiveError(
            f"{BOX_USERS_VARIABLE} is not set, so exec has no box users of the "
            "step's own to run the programs as"
        )
    matched = BOX_USERS.fullmatch(text)
    if matched is None:
        raise PrimitiveError(f"{BOX_USERS_VARIABLE} is not <first>-<last>: {text!r}")
    first, last = int(matched.group(1)), int(matched.group(2))
    if not FIRST_BOX_USER <= first <= last <= LAST_BOX_USER:
        raise PrimitiveError(
            f"{BOX_USERS_VARIABLE} is {text}, not a range within "
            f"{FIRST_BOX_USER} to {LAST_BOX_USER}"
        )
    return range(first, last + 1)


def step_memory_kb() -> int:
    """The step's memory, from `UNICON_STEP_MEMORY_MB`, which forge's
    planner gave the step. The step is capped at it; exec does not work it
    out again."""
    text = os.environ.get(STEP_MEMORY_VARIABLE)
    if text is None:
        raise PrimitiveError(
            f"{STEP_MEMORY_VARIABLE} is not set, so exec does not know the "
            "memory the step was given"
        )
    if re.fullmatch(r"[1-9][0-9]{0,6}", text) is None:
        raise PrimitiveError(
            f"{STEP_MEMORY_VARIABLE} is not a whole number of MB: {text!r}"
        )
    return int(text) * 1024


def set_up_step(users: range, memory_kb: int) -> None:
    """Set the step container up for isolate's boxes, as root. Each part is
    safe to take again, so a step that runs exec twice, as the tests do,
    sets up once.
    """
    check_shape()
    raise_limits()
    try:
        set_up_cgroup(memory_kb)
        set_up_devices()
        ISOLATE_CONFIG.write_text(
            f"box_root = {BOX_ROOT}\n"
            f"lock_root = {LOCK_ROOT}\n"
            f"cg_root = {BOX_CGROUPS}\n"
            f"first_uid = {users.start}\n"
            f"first_gid = {users.start}\n"
            f"num_boxes = {len(users)}\n"
        )
        BOX_ROOT.mkdir(parents=True, exist_ok=True)
        LOCK_ROOT.mkdir(parents=True, exist_ok=True)
        check_launcher()
    except OSError as error:
        raise PrimitiveError(
            f"the step could not be set up for its boxes, {error.filename}: "
            f"{error.strerror}; exec runs as root in a privileged container"
        ) from None


def check_launcher() -> None:
    """Run `LAUNCHER --self-test` once in box 0. A run's box sends its
    standard error nowhere, so a launcher that could not set its filter up
    would end every run as the program's `crashed`; here it is an error of
    the step, with what the launcher said."""
    with tempfile.TemporaryDirectory(prefix="launcher-") as scratch:
        meta = Path(scratch) / "meta"
        with fresh_box(0, LAUNCHER_CHECK_KB):
            done = subprocess.run(
                [
                    ISOLATE,
                    "--cg",
                    "--box-id=0",
                    "--silent",
                    f"--meta={meta}",
                    "--time=5",
                    "--wall-time=10",
                    f"--cg-mem={LAUNCHER_CHECK_KB}",
                    f"--dir=dev={BOX_DEV}:dev",
                    "--run",
                    "--",
                    LAUNCHER,
                    "--self-test",
                ],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                check=False,
            )
        found = read_meta(meta)
    if done.returncode == 0:
        return
    said = done.stderr or found.get("message", "")
    raise PrimitiveError(
        "the box launcher's self-test failed, so no program can run under its "
        f"filter: {isolate_said(exit_code(found, done.returncode), said)}"
    )


def check_shape() -> None:
    """Refuse root Docker's identity map, where a privileged step would be
    the machine's root. exec is meant for a container whose root is a user
    namespace's, as under rootless Docker; this check catches root Docker,
    not every map whose root is the machine's. A development stack, whose
    laptop has root Docker alone, lets it through with
    `UNICON_DEV_ROOT_DOCKER=1`."""
    try:
        first = UID_MAP.read_text().splitlines()[0].split()
    except OSError, IndexError:
        first = None
    if first == ROOT_DOCKER and os.environ.get(DEV_ROOT_DOCKER_VARIABLE) == "1":
        print(
            f"exec: WARNING: {DEV_ROOT_DOCKER_VARIABLE} is set, so this step runs "
            "under root Docker, where a box that breaks out is the machine's root. "
            "Only a development stack may set it.",
            file=sys.stderr,
        )
    elif first is None or first == ROOT_DOCKER:
        raise PrimitiveError(
            "this container has root Docker's identity user ID map, where its "
            "root is the machine's own root; exec runs only where it is a user "
            "namespace's, as under rootless Docker"
        )
    if os.geteuid() != 0:
        raise PrimitiveError(
            "exec runs as root in a privileged container, to make its boxes"
        )


def raise_limits() -> None:
    """Raise exec's own stack and open-files limits to what isolate needs,
    for isolate inherits them; a box gets isolate's own limits, not these.
    Where the container's hard limit is below that, exec does not start,
    rather than have isolate fail on a run's deep tree and end the batch in
    an error."""
    for kind, name, need in (
        (resource.RLIMIT_STACK, "stack", ISOLATE_STACK),
        (resource.RLIMIT_NOFILE, "open files", ISOLATE_OPEN_FILES),
    ):
        soft, hard = resource.getrlimit(kind)
        if hard != resource.RLIM_INFINITY and hard < need:
            raise PrimitiveError(
                f"the container's hard limit on {name}, {hard}, is below the "
                f"{need} isolate needs to give back a box's deepest tree"
            )
        if soft != resource.RLIM_INFINITY and soft < need:
            resource.setrlimit(kind, (need, hard))


def set_up_cgroup(memory_kb: int) -> None:
    """Make the step's cgroup, `step`, and under it `main`, which every
    process in the container's cgroup moves to, and `isolate`, for the
    boxes. A cgroup with processes in it cannot hand controllers to its
    children, hence `main`; a process that will not move, gone already, is
    passed over. Beside `step`, `wipe` is where the GPUs' wipe runs
    (`wipe_gpus`) and `data` where the programs' data is read
    (`read_ahead`)."""
    MAIN_CGROUP.mkdir(parents=True, exist_ok=True)
    for pid in (CGROUP / "cgroup.procs").read_text().split():
        with contextlib.suppress(OSError):
            (MAIN_CGROUP / "cgroup.procs").write_text(pid)
    (CGROUP / "cgroup.subtree_control").write_text(CONTROLLERS)
    (STEP_CGROUP / "cgroup.subtree_control").write_text(CONTROLLERS)
    (STEP_CGROUP / "memory.max").write_text(str(memory_kb * 1024))
    with contextlib.suppress(FileNotFoundError):
        (STEP_CGROUP / "memory.swap.max").write_text("0")
    BOX_CGROUPS.mkdir(exist_ok=True)
    (BOX_CGROUPS / "cgroup.subtree_control").write_text(CONTROLLERS)
    WIPE_CGROUP.mkdir(exist_ok=True)
    DATA_CGROUP.mkdir(exist_ok=True)


def set_up_devices() -> None:
    """Make `BOX_DEV`, the `/dev` every box gets, so a box cannot even name
    the machine's devices. On a machine with a GPU, make `GPU_BOX_DEV` too,
    with the GPUs' devices beside them."""
    make_dev(BOX_DEV, BOX_DEVICES)
    gpus = sorted(
        path.name for path in DEV.iterdir() if GPU_DEVICES.fullmatch(path.name)
    )
    if gpus:
        make_dev(GPU_BOX_DEV, (*BOX_DEVICES, *gpus))


def make_dev(folder: Path, devices: Iterable[str]) -> None:
    """Make `folder` a box's `/dev`, with `devices` bound in from the
    container's."""
    (folder / "shm").mkdir(parents=True, exist_ok=True)
    for name in devices:
        node = folder / name
        if not node.exists():
            node.touch()
        if not node.is_mount():
            mount(DEV / name, node, None, MS_BIND, None)
    for name, target in BOX_LINKS.items():
        if not (folder / name).is_symlink():
            (folder / name).symlink_to(target)


def wipe_gpus() -> None:
    """Fill the GPUs' free memory with zeros (`gpu.py wipe`), so a program
    reads nothing an earlier one left there. Run before each box of a
    program that uses a GPU, once the boxes before it are cleaned up, so
    no process of theirs holds GPU memory. A wipe that fails is an error of
    the step."""
    done = subprocess.run(
        [sys.executable, "-I", str(GPU_SCRIPT), "wipe", str(WIPE_CGROUP)],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        check=False,
    )
    if done.returncode != 0:
        said = isolate_said(done.returncode, done.stderr)
        raise PrimitiveError(f"the GPUs' memory could not be wiped: {said}")


@contextlib.contextmanager
def fresh_box(number: int, size_kb: int) -> Iterator[Path]:
    """Make box `number` afresh and give its folder, a tmpfs of its own; on
    every way out, unmount the tmpfs and clean the box up.

    A tmpfs an earlier item left mounted is unmounted first: isolate
    refuses to clean a box with a mount in it, and `--init` cleans first. A
    fresh box every item is required, not only tidy: a box run twice reads
    the first run's peak memory and kill.
    """
    folder = BOX_ROOT / str(number) / "box"
    if folder.is_mount():
        unmount(folder)
    isolate_box(number, "--init")
    try:
        mount(
            f"box-{number}",
            folder,
            "tmpfs",
            MS_NOSUID | MS_NODEV,
            f"size={size_kb}k,nr_inodes={BOX_INODES},mode=0700",
        )
    except BaseException:
        quietly(lambda: isolate_box(number, "--cleanup"))
        raise
    try:
        yield folder
    except BaseException:
        quietly(lambda: close_box(number, folder))
        raise
    close_box(number, folder)


def close_box(number: int, folder: Path) -> None:
    unmount(folder)
    give_back(BOX_CGROUPS / f"box-{number}")
    isolate_box(number, "--cleanup")


def isolate_box(number: int, action: str) -> None:
    done = subprocess.run(
        [ISOLATE, "--cg", f"--box-id={number}", action],
        capture_output=True,
        check=False,
    )
    if done.returncode != 0:
        said = isolate_said(done.returncode, done.stderr)
        raise PrimitiveError(f"isolate {action} of box {number} failed: {said}")


def mount(
    source: Path | str, target: Path, kind: str | None, flags: int, data: str | None
) -> None:
    result = libc().mount(
        os.fsencode(source),
        os.fsencode(target),
        None if kind is None else kind.encode(),
        ctypes.c_ulong(flags),
        None if data is None else data.encode(),
    )
    if result != 0:
        code = ctypes.get_errno()
        raise PrimitiveError(f"{target} could not be mounted: {os.strerror(code)}")


def unmount(target: Path) -> None:
    if libc().umount2(os.fsencode(target), 0) != 0:
        code = ctypes.get_errno()
        raise PrimitiveError(f"{target} could not be unmounted: {os.strerror(code)}")


def libc() -> ctypes.CDLL:
    return ctypes.CDLL(None, use_errno=True)
