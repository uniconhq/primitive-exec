"""Reproducible public toolchains used by the native image tests only."""

import concurrent.futures
import hashlib
import json
import os
import platform
import tempfile
import urllib.request
from pathlib import Path
from typing import Any

FIXTURE = Path(__file__).parent / "fixtures/environment.lock"
"""The lock of the languages exec 3 ran, C, C++, Java and Python, each with
a package of a source of its own."""
FIXTURES = sorted(FIXTURE.parent.glob("*.lock"))
"""Every fixture lock: `FIXTURE`, and one for each language exec 4 added."""
SOURCES = ("conda", "pypi", "sdists", "build", "maven", "npm")
"""A language lock's lists of pieces."""


def pieces(entry: dict[str, Any]) -> list[dict[str, Any]]:
    """Every piece of one language's lock."""
    return [piece for source in SOURCES for piece in entry.get(source, [])]


def document(platform: str, fixtures: list[Path] = FIXTURES) -> dict[str, Any]:
    """The task's lock for `platform` of every language the `fixtures` lock,
    as its set `task`."""
    languages: dict[str, Any] = {}
    for fixture in fixtures:
        languages |= json.loads(fixture.read_bytes())["sets"]["task"][platform]
    return {"version": 4, "prefix": "/env", "sets": {"task": {platform: languages}}}


def languages_of(lock: dict[str, Any]) -> dict[str, Any]:
    """The languages a lock `document` made locks."""
    (by_platform,) = lock["sets"].values()
    (languages,) = by_platform.values()
    found: dict[str, Any] = languages
    return found


def pieces_root() -> Path:
    """Where the tests keep the pieces they downloaded, across runs."""
    root = Path(
        os.environ.get(
            "UNICON_EXEC_TEST_PIECES",
            str(Path(tempfile.gettempdir()) / "unicon-exec-test-pieces"),
        )
    )
    root.mkdir(exist_ok=True, parents=True)
    return root


def fetch_piece(root: Path, piece: dict[str, Any]) -> None:
    """Download `piece` to `root`, named by its SHA-256, unless it is there."""
    path = root / piece["sha256"]
    if path.is_file() and path.stat().st_size == piece["size"]:
        with path.open("rb") as source:
            if hashlib.file_digest(source, "sha256").hexdigest() == piece["sha256"]:
                return
    url = piece.get("url")
    # PyPI pieces keep the registry's name and version beside their size and digest.
    if not url:
        package = json.loads(
            urllib.request.urlopen(
                f"https://pypi.org/pypi/{piece['name']}/{piece['version']}/json",
                timeout=60,
            ).read()
        )
        url = next(
            row["url"]
            for row in package["urls"]
            if row["digests"]["sha256"] == piece["sha256"]
        )
    with (
        urllib.request.urlopen(url, timeout=120) as source,
        tempfile.NamedTemporaryFile(dir=root, delete=False) as target,
    ):
        temporary = Path(target.name)
        try:
            digest, size = hashlib.sha256(), 0
            while chunk := source.read(1024 * 1024):
                size += len(chunk)
                assert size <= piece["size"], (
                    "a fixture archive is larger than its lock"
                )
                digest.update(chunk)
                target.write(chunk)
            assert size == piece["size"] and digest.hexdigest() == piece["sha256"]
            target.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def downloaded(platform: str, fixtures: list[Path] = FIXTURES) -> Path:
    root = pieces_root()
    lock = document(platform, fixtures)
    records = {
        piece["sha256"]: piece
        for entry in languages_of(lock).values()
        for piece in pieces(entry)
    }
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda piece: fetch_piece(root, piece), records.values()))
    return root


def folder_for(language: str) -> Path:
    """The folder the image under test assembled `language`'s toolchain in,
    named by the lock's fingerprint and the image's toolchain line."""
    from exec.compile.environment import PLATFORMS

    template = Path(os.environ["UNICON_TEST_LOCK"])
    lock = json.loads(template.read_bytes())
    platform_ = PLATFORMS[platform.machine().lower()]
    fingerprint = str(lock["sets"]["task"][platform_][language]["fingerprint"])
    tools = Path("/usr/local/lib/unicon-exec/toolchain").read_text().strip()
    return Path("/cache/envs") / f"{fingerprint}-{tools}"
