"""Environment assembly links each file from the machine's store, lists
the entries it links, and refuses a file it copied."""

import asyncio
import errno
import hashlib
import io
import json
import os
import platform
import resource
import shutil
import signal
import socketserver
import stat
import sys
import tarfile
import threading
import time
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from rattler.exceptions import ExtractError, IoError, LinkError, TransactionError

from exec.compile import cache, environment
from exec.compile.environment import Toolchain
from exec.shared import PrimitiveError

TOOLS = hashlib.sha256(b"tools").hexdigest()
"""The toolchain line the tests' exec has."""
NEWER = hashlib.sha256(b"newer tools").hexdigest()
"""The toolchain line of another exec on the same machine."""
WHEEL = "example-1.0-py3-none-any.whl"
PACKAGE = "python-3.14-0"
"""The conda package the tests' installer links, by its store entry."""
ARCHIVE = "Archive0"
"""The uv cache entry the tests' installer links the wheel from."""
SITE = "lib/python3.14/site-packages"
MACHINE = environment.PLATFORMS[platform.machine().lower()]
"""The lock's platform for the machine the tests run on."""


@dataclass
class Installs:
    """What the tests' installers were handed and how they install: each
    prefix uv installed into and the wheels it was handed, and whether a
    file is copied rather than linked, as across two filesystems. rattler
    installs in a child process, so its prefix is read from what it
    wrote."""

    wheels: list[tuple[Path, Path]] = field(default_factory=list)
    copy: bool = False


def setup_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Path, Path, Path, Installs]:
    """A work folder with a lock of one conda package and one wheel, the
    machine's cache, and installers that stand in for rattler and uv: each
    links its files from an entry it makes in the store, writes the files
    the real one writes itself, and records what it was handed."""
    root = tmp_path / "work"
    root.mkdir()
    machine = tmp_path / "cache"
    machine.mkdir()
    monkeypatch.setattr(cache, "CACHE", machine)
    toolchain = tmp_path / "toolchain"
    toolchain.write_text(TOOLS + "\n")
    monkeypatch.setattr(cache, "TOOLCHAIN", toolchain)
    monkeypatch.setattr(environment, "ENV", tmp_path / "env")
    installs = Installs()

    def place(source: Path, target: Path) -> None:
        target.parent.mkdir(parents=True, exist_ok=True)
        if installs.copy:
            shutil.copyfile(source, target)
        else:
            os.link(source, target)

    async def installed(
        root: Path,
        pieces: dict[str, str],
        records: list[dict[str, Any]],
        target: Path,
        platform: str,
    ) -> None:
        entry = machine / "store" / "conda" / PACKAGE
        if not entry.exists():
            (entry / "bin").mkdir(parents=True)
            (entry / "bin/python3").write_text("python")
            (entry / "etc").mkdir()
            (entry / "etc/python.cfg").write_text("prefix=PLACEHOLDER\n")
        place(entry / "bin/python3", target / "bin/python3")
        (target / "etc").mkdir()
        (target / "etc/python.cfg").write_text(f"prefix={target}\n")
        (target / SITE).mkdir(parents=True)
        (target / "conda-meta").mkdir()
        paths = [
            {"_path": "bin/python3", "path_type": "hardlink"},
            {
                "_path": "etc/python.cfg",
                "path_type": "hardlink",
                "prefix_placeholder": "PLACEHOLDER",
            },
        ]
        (target / "conda-meta" / f"{PACKAGE}.json").write_text(
            json.dumps(
                {"extracted_package_dir": str(entry), "paths_data": {"paths": paths}}
            )
        )
        (target / "CACHEDIR.TAG").write_text("Signature\n")

    def wheel_installed(prefix: Path, wheel: Path) -> None:
        installs.wheels.append((prefix, wheel))
        archive = machine / "store" / "uv" / "archive-v0" / ARCHIVE
        if not archive.exists():
            (archive / "example").mkdir(parents=True)
            (archive / "example/__init__.py").write_text("answer = 42\n")
            (archive / "example-1.0.dist-info").mkdir()
            (archive / "example-1.0.dist-info/METADATA").write_text("Name: example\n")
        site = prefix / SITE
        for name in ("example/__init__.py", "example-1.0.dist-info/METADATA"):
            place(archive / name, site / name)
        dist = site / "example-1.0.dist-info"
        (dist / "INSTALLER").write_text("uv\n")
        (dist / "REQUESTED").write_text("")
        (dist / "RECORD").write_text("example/__init__.py,,\n../../../bin/example,,\n")
        (prefix / "bin/example").write_text(f"#!{prefix}/bin/python3\nimport example\n")

    monkeypatch.setattr(environment, "install_conda", installed)
    monkeypatch.setattr(environment, "install_wheel", wheel_installed)
    lock = root / "lock.json"
    built = root / "piece"
    with zipfile.ZipFile(built, "w") as archive:
        archive.writestr("example/__init__.py", "answer = 42\n")
    wheel = stored(lock, built)
    digest = wheel.name
    lock.write_text(
        json.dumps(
            {
                "version": 5,
                "prefix": "/env",
                "sets": {
                    "task": {
                        MACHINE: {
                            "python": {
                                "fingerprint": "a" * 64,
                                "conda": [
                                    {
                                        "sha256": "b" * 64,
                                        "file_name": "python.conda",
                                        "size": 1,
                                        "record": {"name": "python", "version": "3.14"},
                                    }
                                ],
                                "pypi": [
                                    {
                                        "sha256": digest,
                                        "file_name": WHEEL,
                                        "size": wheel.stat().st_size,
                                    }
                                ],
                                "maven": [],
                                "npm": [],
                                "asked": {},
                            }
                        }
                    }
                },
            }
        )
    )
    return root, lock, wheel, installs


def make_lock() -> environment.Lock:
    """A lock of no packages, for a step that installs none."""
    return environment.Lock("a" * 64, "linux-64", {}, [], [], [], [], [], None)


def store(lock: Path) -> Path:
    return lock.parent / "store"


def stored(lock: Path, piece: Path) -> Path:
    digest = hashlib.sha256(piece.read_bytes()).hexdigest()
    store(lock).mkdir(exist_ok=True)
    return Path(shutil.copyfile(piece, store(lock) / digest))


def locked(lock: Path) -> environment.LockedSet:
    """The environment input of the set `task` of `lock`."""
    return environment.LockedSet(lock, "task", store(lock).as_uri())


def held(document: dict[str, Any]) -> dict[str, Any]:
    """The languages a lock document locks in its set for this machine."""
    found: dict[str, Any] = document["sets"]["task"][MACHINE]
    return found


def assembled(root: Path, lock: Path, language: str) -> Path:
    return environment.assembled(root, environment.read_lock(locked(lock), language))


def test_a_folder_links_its_files_from_the_store_lists_its_entries_and_is_reused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A file of its own is read-only, a linked one keeps the store's mode,
    and the wheel is handed to uv from its copy in the store, which a second
    assembly leaves untouched, since uv keys its unpacked copy by the file's
    inode change time."""
    root, lock, wheel, installs = setup_environment(tmp_path, monkeypatch)
    digest = hashlib.sha256(wheel.read_bytes()).hexdigest()
    store = cache.CACHE / "store"
    folder = assembled(root, lock, "python")
    assert stat.S_IMODE(folder.stat().st_mode) == 0o755
    listed = json.loads((folder / "ready.json").read_text())
    entries = [f"conda/{PACKAGE}", f"uv/archive-v0/{ARCHIVE}", f"wheels/{digest}"]
    assert listed == environment.marker("a" * 64, TOOLS) | {"store": entries}
    module = folder / SITE / "example/__init__.py"
    unpacked = store / "uv/archive-v0" / ARCHIVE / "example/__init__.py"
    assert module.samefile(unpacked)
    python = store / "conda" / PACKAGE / "bin/python3"
    assert (folder / "bin/python3").samefile(python)
    assert stat.S_IMODE(module.stat().st_mode) & 0o200
    assert not stat.S_IMODE((folder / "etc/python.cfg").stat().st_mode) & 0o222
    assert stat.S_IMODE((folder / "etc").stat().st_mode) == 0o555
    stored = store / "wheels" / digest / WHEEL
    assert stored.read_bytes() == wheel.read_bytes()
    assert not stat.S_IMODE(stored.stat().st_mode) & 0o222
    assert [path.name for path in stored.parent.iterdir()] == [WHEEL]
    assert [wheel for _, wheel in installs.wheels] == [stored]
    wheel.unlink()
    assert assembled(root, lock, "python") == folder
    assert len(installs.wheels) == 1
    changed = stored.stat().st_ctime_ns
    cache.TOOLCHAIN.write_text(NEWER + "\n")
    assembled(root, lock, "python")
    assert stored.stat().st_ctime_ns == changed
    assert len(installs.wheels) == 2


def npm_tarball(path: Path, members: list[tuple[tarfile.TarInfo, bytes]]) -> str:
    with tarfile.open(path, "w:gz") as archive:
        for member, content in members:
            member.size = len(content)
            archive.addfile(member, io.BytesIO(content))
    return hashlib.sha256(path.read_bytes()).hexdigest()


def tar_member(name: str, kind: bytes = tarfile.REGTYPE, mode: int = 0o644) -> Any:
    member = tarfile.TarInfo(name)
    member.type, member.mode = kind, mode
    if kind == tarfile.SYMTYPE:
        member.linkname = "/etc/passwd"
    return member


def test_maven_jars_and_npm_packages_are_placed_from_the_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A locked jar is linked into `lib/java/` and an npm package into its
    place under `lib/`, each from its store entry, `files/<sha256>/`,
    unpacked once and read-only, which the folder's `ready.json` lists; an
    npm tarball's first folder is dropped and what npm would not write, a
    link or a path out, is passed over."""
    root, lock, _, _ = setup_environment(tmp_path, monkeypatch)
    jar = root / "jar-piece"
    jar.write_bytes(b"PK jar")
    jar_digest = hashlib.sha256(jar.read_bytes()).hexdigest()
    tarball = root / "npm-piece"
    npm_digest = npm_tarball(
        tarball,
        [
            (tar_member("package/index.js"), b"module.exports = 1\n"),
            (tar_member("package/bin/run", mode=0o755), b"#!/usr/bin/env node\n"),
            (tar_member("package/../../escape"), b"out"),
            (tar_member("package/link", tarfile.SYMTYPE), b""),
        ],
    )
    stored(lock, jar)
    stored(lock, tarball)
    document = json.loads(lock.read_text())
    language = held(document)["python"]
    language["maven"] = [
        {"sha256": jar_digest, "file_name": "lib-1.0.jar", "size": 6},
    ]
    language["npm"] = [
        {
            "sha256": npm_digest,
            "path": "node_modules/a/node_modules/@b/c",
            "size": tarball.stat().st_size,
        }
    ]
    lock.write_text(json.dumps(document))
    store = cache.CACHE / "store" / "files"
    folder = assembled(root, lock, "python")
    assert (folder / "lib/java/lib-1.0.jar").samefile(
        store / jar_digest / cache.STORED_JAR
    )
    placed = folder / "lib/node_modules/a/node_modules/@b/c"
    assert sorted(path.name for path in placed.rglob("*")) == [
        "bin",
        "index.js",
        "run",
    ]
    assert (placed / "index.js").samefile(store / npm_digest / "index.js")
    assert stat.S_IMODE((placed / "index.js").stat().st_mode) == 0o444
    assert stat.S_IMODE((placed / "bin/run").stat().st_mode) == 0o555
    assert stat.S_IMODE((store / npm_digest).stat().st_mode) == 0o555
    listed = json.loads((folder / "ready.json").read_text())["store"]
    assert {f"files/{jar_digest}", f"files/{npm_digest}"} <= set(listed)
    assert not (tmp_path / "escape").exists()
    assert sorted(path.name for path in store.iterdir()) == sorted(
        [jar_digest, npm_digest]
    )


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("maven", {"file_name": "../x.jar"}, "is not a plain jar name"),
        ("npm", {"path": "node_modules/../x"}, "place .* is not safe"),
        ("npm", {"path": "lib/x"}, "place .* is not safe"),
    ],
)
def test_a_jar_or_npm_package_placed_outside_its_folder_is_refused(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    field: str,
    value: dict[str, str],
    message: str,
) -> None:
    root, lock, _, _ = setup_environment(tmp_path, monkeypatch)
    piece = root / "piece-2"
    piece.write_bytes(b"x")
    digest = hashlib.sha256(b"x").hexdigest()
    stored(lock, piece)
    document = json.loads(lock.read_text())
    shape = {
        "sha256": digest,
        "size": 1,
        "file_name": "x.jar",
        "path": "node_modules/x",
    }
    held(document)["python"][field] = [shape | value]
    lock.write_text(json.dumps(document))
    with pytest.raises(PrimitiveError, match=message):
        assembled(root, lock, "python")


def test_a_stored_wheel_that_is_not_the_wheel_its_name_says_is_copied_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, lock, wheel, _ = setup_environment(tmp_path, monkeypatch)
    digest = hashlib.sha256(wheel.read_bytes()).hexdigest()
    stored = cache.CACHE / "store" / "wheels" / digest / WHEEL
    stored.parent.mkdir(parents=True)
    stored.write_bytes(b"not the wheel")
    assembled(root, lock, "python")
    assert stored.read_bytes() == wheel.read_bytes()
    assert [path.name for path in stored.parent.parent.iterdir()] == [digest]


def test_what_a_power_cut_left_half_written_is_unpacked_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An environment names its store entries once they are on the disk, so
    after a power cut an entry no environment names is not trusted."""
    root, lock, _, _ = setup_environment(tmp_path, monkeypatch)

    def power_cut() -> None:
        raise KeyboardInterrupt

    with monkeypatch.context() as cut, pytest.raises(KeyboardInterrupt):
        cut.setattr(os, "sync", power_cut)
        assembled(root, lock, "python")
    file = cache.CACHE / "store" / "conda" / PACKAGE / "bin/python3"
    assert file.exists() and not list((cache.CACHE / "envs").glob("*/ready.json"))
    file.write_text("")
    monkeypatch.setattr(cache, "machine_started", lambda: time.time() + 1)
    folder = assembled(root, lock, "python")
    assert (folder / "bin/python3").read_text() == "python"


def test_two_packages_installing_one_file_are_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The package installed last would win the file, and the other's
    record still claim it, so a lock where two packages, a wheel and a
    conda package here, install the same file is refused, naming it."""
    root, lock, _, _ = setup_environment(tmp_path, monkeypatch)
    install = environment.install_wheel

    def clashing(prefix: Path, wheel: Path) -> None:
        install(prefix, wheel)
        dist = prefix / SITE / "example-1.0.dist-info"
        with (dist / "RECORD").open("a") as record:
            record.write("../../../bin/python3,,\n")

    monkeypatch.setattr(environment, "install_wheel", clashing)
    with pytest.raises(
        PrimitiveError,
        match=f"{PACKAGE} and example-1.0.dist-info, install the same file bin/python3",
    ):
        assembled(root, lock, "python")


def test_two_wheels_may_install_one_file_as_with_pip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Some projects ship a stray file, such as `docs/conf.py`, at the top of
    their wheel."""
    root, lock, _, _ = setup_environment(tmp_path, monkeypatch)
    install = environment.install_wheel

    def sharing(prefix: Path, wheel: Path) -> None:
        install(prefix, wheel)
        other = prefix / SITE / "other-1.0.dist-info"
        other.mkdir()
        (other / "INSTALLER").write_text("uv")
        (other / "RECORD").write_text("example/__init__.py,,\n")

    monkeypatch.setattr(environment, "install_wheel", sharing)
    assert (assembled(root, lock, "python") / SITE / "example/__init__.py").is_file()


def test_a_record_a_wheel_carries_for_what_it_bundles_is_uvs_own_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """uv copies every file named RECORD, as those of the packages setuptools
    bundles, and links the rest."""
    root, lock, _, _ = setup_environment(tmp_path, monkeypatch)
    install = environment.install_wheel
    bundled = f"{SITE}/example/_vendor/six-1.0.dist-info/RECORD"

    def bundling(prefix: Path, wheel: Path) -> None:
        install(prefix, wheel)
        (prefix / bundled).parent.mkdir(parents=True)
        (prefix / bundled).write_text("six.py,,\n")
        with (prefix / SITE / "example-1.0.dist-info/RECORD").open("a") as record:
            record.write("example/_vendor/six-1.0.dist-info/RECORD,,\n")

    monkeypatch.setattr(environment, "install_wheel", bundling)
    assert (assembled(root, lock, "python") / bundled).is_file()


def test_a_wheels_record_may_quote_a_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """RECORD is CSV, so a name with a comma in it is quoted. uv writes what
    is in `bin/`, and a file of a name exec misread would be refused as one
    that is not the store's."""
    root, lock, _, _ = setup_environment(tmp_path, monkeypatch)
    install = environment.install_wheel

    def quoting(prefix: Path, wheel: Path) -> None:
        install(prefix, wheel)
        (prefix / "bin/one,two").write_text("#!/env/bin/python3\n")
        with (prefix / SITE / "example-1.0.dist-info/RECORD").open("a") as record:
            record.write('"../../../bin/one,two",,\n')

    monkeypatch.setattr(environment, "install_wheel", quoting)
    assert (assembled(root, lock, "python") / "bin/one,two").is_file()


def test_a_conda_package_may_leave_out_which_tool_installed_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, lock, _, _ = setup_environment(tmp_path, monkeypatch)
    install = environment.install_wheel

    def beside(prefix: Path, wheel: Path) -> None:
        install(prefix, wheel)
        (prefix / SITE / "pycairo-1.29.2.dist-info").mkdir()

    monkeypatch.setattr(environment, "install_wheel", beside)
    assert assembled(root, lock, "python").is_dir()


def test_a_file_copied_rather_than_linked_fails_the_assembly_by_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A store on another filesystem than the folder makes both tools copy,
    rattler without a word, and the folder is refused rather than made of
    copies, nothing of it left under its name."""
    root, lock, _, installs = setup_environment(tmp_path, monkeypatch)
    installs.copy = True
    with pytest.raises(PrimitiveError, match="bin/python3 was copied rather than"):
        assembled(root, lock, "python")
    assert list((cache.CACHE / "envs").iterdir()) == []


def test_the_build_goes_through_env_and_where_it_cannot_the_step_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both installers write into the folder through `/env`, a link removed
    after, so each writes `/env` where it names its prefix. Where `/env`
    cannot be made, the step fails, saying so, and nothing is assembled."""
    root, lock, _, installs = setup_environment(tmp_path, monkeypatch)
    link = environment.ENV
    made = assembled(root, lock, "python")
    assert (made / "etc/python.cfg").read_text() == f"prefix={link}\n"
    assert [prefix for prefix, _ in installs.wheels] == [link]
    assert not link.exists() and not link.is_symlink()
    monkeypatch.setattr(environment, "ENV", tmp_path / "missing" / "env")
    cache.TOOLCHAIN.write_text(NEWER + "\n")
    with pytest.raises(
        PrimitiveError,
        match=r"could not link .*/missing/env to .*: No such file or directory$",
    ):
        assembled(root, lock, "python")
    assert len(installs.wheels) == 1
    assert [each.name for each in (cache.CACHE / "envs").iterdir()] == [made.name]


def test_conda_installs_in_a_child_process_that_frees_its_memory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The conda packages install in a child process: what it writes is
    there after, and the memory it takes is the child's, freed as it exits,
    never exec's own."""
    monkeypatch.setattr(environment, "ENV", tmp_path / "env")
    environment.ENV.mkdir()
    held: list[bytes] = []

    async def installed(*given: object) -> None:
        held.append(b"\x01" * 300 * 1024 * 1024)
        (environment.ENV / "pid").write_text(str(os.getpid()))

    monkeypatch.setattr(environment, "install_conda", installed)
    own = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    environment.install_apart(tmp_path, make_lock())
    assert int((environment.ENV / "pid").read_text()) != os.getpid()
    assert held == []
    mb = 1024 * 1024 if sys.platform == "darwin" else 1024
    children = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss
    assert children >= 300 * mb
    assert resource.getrusage(resource.RUSAGE_SELF).ru_maxrss - own < 100 * mb


def test_what_the_child_raises_or_its_end_is_the_steps_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def refused(*given: object) -> None:
        raise PrimitiveError("a conda piece does not match its SHA-256 and size")

    async def killed(*given: object) -> None:
        os.kill(os.getpid(), signal.SIGKILL)

    async def exited(*given: object) -> None:
        os._exit(3)

    async def full(*given: object) -> None:
        try:
            raise OSError(errno.ENOSPC, "No space left on device")
        except OSError as error:
            raise PrimitiveError(
                "the locked conda environment could not be installed"
            ) from (error)

    async def unpicklable(*given: object) -> None:
        raise PrimitiveError("could not be installed") from LinkError("link")

    monkeypatch.setattr(environment, "install_conda", refused)
    with pytest.raises(PrimitiveError, match="does not match its SHA-256"):
        environment.install_apart(tmp_path, make_lock())
    # main reads a full disk from the cause.
    monkeypatch.setattr(environment, "install_conda", full)
    with pytest.raises(PrimitiveError) as raised:
        environment.install_apart(tmp_path, make_lock())
    assert isinstance(raised.value.__cause__, OSError)
    assert raised.value.__cause__.errno == errno.ENOSPC
    monkeypatch.setattr(environment, "install_conda", unpicklable)
    with pytest.raises(PrimitiveError, match="could not be installed") as raised:
        environment.install_apart(tmp_path, make_lock())
    assert raised.value.__cause__ is None
    monkeypatch.setattr(environment, "install_conda", killed)
    with pytest.raises(PrimitiveError, match=r"installer was killed by signal 9$"):
        environment.install_apart(tmp_path, make_lock())
    monkeypatch.setattr(environment, "install_conda", exited)
    with pytest.raises(PrimitiveError, match=r"installer exited with code 3$"):
        environment.install_apart(tmp_path, make_lock())


@pytest.mark.parametrize(
    ("answer", "said"),
    [
        (b"HTTP/1.0 404 Not Found\r\n\r\n", "HTTP Error 404: Not Found"),
        (b"not http at all\r\n", "not http at all\r\n"),
        (
            b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\nzz\r\n",
            "IncompleteRead(0 bytes read)",
        ),
        (b"", "Remote end closed connection without response"),
    ],
    ids=["refused", "no-status", "broken-off", "closed"],
)
def test_a_conda_piece_that_cannot_be_fetched_is_the_steps_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, answer: bytes, said: str
) -> None:
    """It is fetched in the installer's child process, so what is raised has
    to come back from there whatever the server did."""

    class Answers(socketserver.StreamRequestHandler):
        def handle(self) -> None:
            while self.rfile.readline().strip():
                pass
            self.wfile.write(answer)

    async def fetching(fetched: Path, *given: object) -> None:
        server = socketserver.TCPServer(("127.0.0.1", 0), Answers)
        threading.Thread(target=server.handle_request, daemon=True).start()
        links = {TOOLS: f"http://127.0.0.1:{server.server_address[1]}/piece"}
        cache.fetch(links, {"sha256": TOOLS, "size": 1}, fetched)

    # macOS cannot look up its proxies in a forked child.
    monkeypatch.setenv("no_proxy", "*")
    monkeypatch.setattr(environment, "install_conda", fetching)
    with pytest.raises(PrimitiveError) as raised:
        environment.install_apart(tmp_path, make_lock())
    assert str(raised.value) == (
        f"the environment piece {TOOLS} could not be fetched: {said}"
    )


def test_an_installed_link_out_of_the_folder_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, lock, _, _ = setup_environment(tmp_path, monkeypatch)
    install = environment.install_wheel

    def escaping(prefix: Path, wheel: Path) -> None:
        install(prefix, wheel)
        (prefix / SITE / "escape").symlink_to(tmp_path)

    monkeypatch.setattr(environment, "install_wheel", escaping)
    with pytest.raises(PrimitiveError, match="links outside its environment"):
        assembled(root, lock, "python")


def test_a_folder_is_ready_only_with_its_fingerprint_prefix_and_toolchain_line(
    tmp_path: Path,
) -> None:
    (tmp_path / "ready.json").write_text(
        json.dumps(environment.marker("a" * 64, TOOLS) | {"store": ["conda/x"]})
    )
    assert environment.ready(tmp_path, "a" * 64, TOOLS)
    assert not environment.ready(tmp_path, "a" * 64, NEWER)
    assert not environment.ready(tmp_path, "c" * 64, TOOLS)
    (tmp_path / "ready.json").write_text("[]")
    assert not environment.ready(tmp_path, "a" * 64, TOOLS)


def test_two_toolchain_lines_give_two_folders(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A folder is named by the lock's fingerprint and the toolchain line,
    so an exec of another line assembles a folder of its own and leaves the
    first's."""
    root, lock, _, _ = setup_environment(tmp_path, monkeypatch)
    first = assembled(root, lock, "python")
    inode = first.stat().st_ino
    cache.TOOLCHAIN.write_text(NEWER + "\n")
    second = assembled(root, lock, "python")
    for folder, line in ((first, TOOLS), (second, NEWER)):
        assert folder.name == f"{'a' * 64}-{line}"
        marker = json.loads((folder / "ready.json").read_text())
        assert marker.items() >= environment.marker("a" * 64, line).items()
    assert first.stat().st_ino == inode
    assert set((cache.CACHE / "envs").iterdir()) == {first, second}


def test_a_toolchain_line_that_is_not_a_sha256_is_a_named_step_fault(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An image whose line is not one was built wrong, and could share a
    folder with another that assembles differently."""
    root, lock, _, _ = setup_environment(tmp_path, monkeypatch)
    cache.TOOLCHAIN.write_text("tools\n")
    with pytest.raises(PrimitiveError, match="is not a SHA-256"):
        assembled(root, lock, "python")


def test_a_wrong_or_missing_piece_is_a_primitive_fault(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A piece is fetched from its link into a folder of the step's own,
    removed after, and checked against its SHA-256 and size."""
    root, lock, wheel, _ = setup_environment(tmp_path, monkeypatch)
    wheel.write_bytes(b"not the wheel")
    with pytest.raises(PrimitiveError, match="does not match"):
        assembled(root, lock, "python")
    wheel.unlink()
    with pytest.raises(
        PrimitiveError, match=r"piece [0-9a-f]{64} could not be fetched"
    ):
        assembled(root, lock, "python")
    assert list(root.glob("pieces-*")) == []


@pytest.mark.parametrize(
    "spoil",
    [
        lambda lock: lock.update(version=4),
        lambda lock: lock.update(prefix="/usr"),
        lambda lock: held(lock)["python"].update(fingerprint=7),
        lambda lock: held(lock)["python"].update(conda={}),
        lambda lock: held(lock)["python"]["conda"][0].pop("size"),
        lambda lock: held(lock)["python"]["conda"][0].update(size=True),
        lambda lock: held(lock)["python"]["conda"][0].update(record=[]),
        lambda lock: held(lock)["python"]["pypi"][0].update(size="1"),
        lambda lock: held(lock)["python"]["pypi"].append(None),
        lambda lock: held(lock)["python"].update(maven=[{"sha256": "a"}]),
        lambda lock: held(lock)["python"].update(npm=[{"path": 1}]),
        lambda lock: held(lock)["python"].update(asked=[]),
        lambda lock: held(lock)["python"].update(asked={"conda": [1]}),
        lambda lock: held(lock)["python"].update(asked={"edition": "2024"}),
        lambda lock: held(lock)["python"].pop("npm"),
        lambda lock: held(lock)["python"].pop("asked"),
        lambda lock: lock.update(sets=[]),
    ],
)
def test_a_lock_of_the_wrong_shape_is_a_named_step_fault(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, spoil: Any
) -> None:
    root, lock, _, _ = setup_environment(tmp_path, monkeypatch)
    document = json.loads(lock.read_text())
    spoil(document)
    lock.write_text(json.dumps(document))
    with pytest.raises(PrimitiveError, match="lock could not be read"):
        assembled(root, lock, "python")


def test_a_rust_lock_names_its_edition(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, lock, _, _ = setup_environment(tmp_path, monkeypatch)
    document = json.loads(lock.read_text())
    held(document)["rust"] = held(document).pop("python")
    lock.write_text(json.dumps(document))
    with pytest.raises(PrimitiveError, match="lock could not be read"):
        environment.read_lock(locked(lock), "rust")
    held(document)["rust"]["asked"] = {"edition": "2021"}
    lock.write_text(json.dumps(document))
    assert environment.read_lock(locked(lock), "rust").edition == "2021"


def test_a_set_that_locks_nothing_for_this_machine_is_a_named_step_fault(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, lock, _, _ = setup_environment(tmp_path, monkeypatch)
    document = json.loads(lock.read_text())
    document["sets"]["task"] = {"linux-sparc": held(document)}
    lock.write_text(json.dumps(document))
    with pytest.raises(PrimitiveError, match="locks nothing for this machine"):
        environment.read_lock(locked(lock), "python")


@pytest.mark.parametrize(
    "error",
    [
        LinkError("link"),
        IoError("io"),
        ExtractError("extract"),
        TransactionError("transaction"),
        OSError("record"),
        TypeError("size"),
    ],
)
def test_what_rattler_raises_installing_is_a_named_step_fault(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    async def failed(*_: object) -> None:
        raise error

    monkeypatch.setattr(environment, "install_records", failed)
    with pytest.raises(PrimitiveError, match="could not be installed"):
        asyncio.run(
            environment.install_conda(
                tmp_path, {}, [], tmp_path / "target", "linux-aarch64"
            )
        )


def test_a_malformed_conda_record_is_a_named_step_fault(tmp_path: Path) -> None:
    piece = tmp_path / "piece"
    piece.write_bytes(b"conda")
    digest = hashlib.sha256(b"conda").hexdigest()
    records = [{"sha256": digest, "file_name": "python.conda", "size": 5, "record": {}}]
    with pytest.raises(PrimitiveError, match="could not be installed"):
        asyncio.run(
            environment.install_conda(
                tmp_path,
                {digest: piece.as_uri()},
                records,
                tmp_path / "target",
                "linux-aarch64",
            )
        )


def test_two_programs_of_one_set_assemble_its_toolchain_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from exec import inputs, programs
    from exec.compile.build import Built

    root, lock, _, _ = setup_environment(tmp_path, monkeypatch)
    monkeypatch.setattr(programs, "box_users", lambda: [60000, 60001])
    monkeypatch.setattr(programs, "step_memory_kb", lambda: 1024 * 1024)
    monkeypatch.setattr(programs, "check_room", lambda *_: None)
    monkeypatch.setattr(programs, "set_up_step", lambda *_: None)

    def refused(*_: object, toolchain: Toolchain) -> Built:
        toolchain.folder()
        return Built("refused", None)

    monkeypatch.setattr(programs, "build", refused)
    item = inputs.Item(
        run="main",
        number=1,
        programs=tuple(
            inputs.Entry(
                name, inputs.Source((root / name,), "python", None, locked(lock)), 64
            )
            for name in ("contestant", "judge")
        ),
    )
    outputs = programs.run_batch(root, [item])[0]["outputs"]
    assert isinstance(outputs, dict) and outputs["outcome"] == "compile_error"
    said = capsys.readouterr().err
    assert said.count("exec: assembled environment") == 1
    assert "exec: reused" not in said


@pytest.mark.parametrize(
    ("language", "content", "assembles"),
    [
        ("cpp", b"\x7fELF native", False),
        ("python", b"python", True),
    ],
)
def test_a_cached_compile_assembles_the_toolchain_only_for_a_box_that_needs_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    language: str,
    content: bytes,
    assembles: bool,
) -> None:
    """A compile the machine's cache holds assembles no toolchain folder,
    and a native program runs without one; a Python or Java program runs on
    its toolchain at `/env`, assembled before any run."""
    from exec import inputs, programs
    from exec.compile.build import Built

    root, lock, _, _ = setup_environment(tmp_path, monkeypatch)
    document = json.loads(lock.read_text())
    held(document)["cpp"] = held(document)["python"] | {
        "fingerprint": "c" * 64,
        "pypi": [],
    }
    lock.write_text(json.dumps(document))
    if content == b"python":
        with zipfile.ZipFile(tmp_path / "program", "w") as archive:
            archive.comment = b"main.py"
            archive.writestr("main.py", "pass\n")
        content = (tmp_path / "program").read_bytes()
    monkeypatch.setattr(programs, "box_users", lambda: [60000])
    monkeypatch.setattr(programs, "step_memory_kb", lambda: 1024 * 1024)
    monkeypatch.setattr(programs, "check_room", lambda *_: None)
    monkeypatch.setattr(programs, "set_up_step", lambda *_: None)
    monkeypatch.setattr(programs, "check_memory", lambda *_: None)
    monkeypatch.setattr(programs, "read_ahead", lambda *_: None)
    folders: list[Path] = []

    def from_the_cache(
        program: tuple[Path, ...],
        language: str,
        entry: str | None,
        work: Path,
        *,
        toolchain: Toolchain,
    ) -> Built:
        work.mkdir()
        (work / "program").write_bytes(content)
        return Built("", work / "program")

    def ran(
        root: Path, item: inputs.Item, compiled: dict[Any, Any], *_: object
    ) -> dict[str, object]:
        (own,) = compiled.values()
        folders.append(own.toolchain.environment)
        return {"outcome": "finished"}

    monkeypatch.setattr(programs, "build", from_the_cache)
    monkeypatch.setattr(programs, "run_item", ran)
    source = inputs.Source((root / "main",), language, None, locked(lock))
    item = inputs.Item(
        run="main",
        number=1,
        programs=(inputs.Entry("main", source, 64),),
        form="one",
    )
    programs.run_batch(root, [item])
    (found,) = folders
    assert (found is not None) == assembles
    assert [path.name for path in (cache.CACHE / "envs").glob("*")] == (
        [f"{'a' * 64}-{TOOLS}"] if assembles else []
    )


def test_an_unsafe_missing_or_wrong_conda_piece_is_a_step_fault(
    tmp_path: Path,
) -> None:
    digest = "a" * 64
    records = [{"sha256": digest, "file_name": "python.conda", "size": 1, "record": {}}]
    piece = tmp_path / "piece"
    unsafe = [records[0] | {"file_name": "../python.conda"}]
    with pytest.raises(PrimitiveError, match="names an unsafe conda piece"):
        asyncio.run(
            environment.install_conda(
                tmp_path,
                {digest: piece.as_uri()},
                unsafe,
                tmp_path / "target",
                "linux-aarch64",
            )
        )
    with pytest.raises(PrimitiveError, match="could not be fetched"):
        asyncio.run(
            environment.install_conda(
                tmp_path,
                {digest: piece.as_uri()},
                records,
                tmp_path / "target",
                "linux-aarch64",
            )
        )
    piece.write_bytes(b"x")
    with pytest.raises(PrimitiveError, match="does not match"):
        asyncio.run(
            environment.install_conda(
                tmp_path,
                {digest: piece.as_uri()},
                records,
                tmp_path / "target",
                "linux-aarch64",
            )
        )
