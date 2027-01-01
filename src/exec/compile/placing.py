"""Placing the files of a toolchain's packages in its folder, each a hard link
of its store entry's. Links between them are made only once every file is
placed, so that no file is ever written through one."""

import contextlib
import os
from collections.abc import Iterable
from pathlib import Path, PurePosixPath

from exec.shared import PrimitiveError


class TakenError(PrimitiveError):
    """Another package has the path. Only conda says which of its own then
    has it."""

    def __init__(self, path: PurePosixPath, package: str) -> None:
        super().__init__(path, package)

    def __str__(self) -> str:
        path, package = self.args
        return (
            f"two locked packages, {package} among them, install the same file {path}"
        )


class Placing:
    """What the packages of a toolchain place in its `folder`."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder
        self.links: dict[PurePosixPath, str] = {}

    def target(self, path: PurePosixPath, package: str) -> Path:
        """Where `path` is in the folder, the folders around it made."""
        if path.is_absolute() or ".." in path.parts:
            raise PrimitiveError(
                f"the locked package {package} installs a file outside its "
                f"environment, {path}"
            )
        if path in self.links or not self.links.keys().isdisjoint(path.parents):
            raise TakenError(path, package)
        target = self.folder / path
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
        except FileExistsError, NotADirectoryError:
            raise TakenError(path, package) from None
        return target

    def file(self, source: Path, path: PurePosixPath, package: str) -> None:
        """Link the store's file at `source`."""
        try:
            os.link(source, self.target(path, package))
        except FileExistsError:
            raise TakenError(path, package) from None

    def tree(
        self,
        entry: Path,
        package: str,
        within: PurePosixPath,
        shared: set[PurePosixPath] | None = None,
    ) -> None:
        """Link every file of the store `entry` in the folder `within`, and make
        its empty folders. One in
        `shared`, the files of the wheels before it, is replaced, as with
        pip."""
        for directory, folders, names in entry.walk():
            if not folders and not names:
                with contextlib.suppress(TakenError):
                    self.target(within / directory.relative_to(entry) / "_", package)
            for name in names:
                source = directory / name
                path = within / source.relative_to(entry)
                if shared is not None:
                    if path in shared:
                        (self.folder / path).unlink()
                    shared.add(path)
                self.file(source, path, package)

    def written(
        self, parts: Iterable[bytes | memoryview], path: PurePosixPath, package: str
    ) -> Path:
        """Write a file of the folder's own."""
        target = self.target(path, package)
        try:
            with target.open("xb") as copy:
                copy.writelines(parts)
        except FileExistsError:
            raise TakenError(path, package) from None
        return target

    def link(self, to: str, path: PurePosixPath, package: str) -> None:
        if self.target(path, package).exists(follow_symlinks=False):
            raise TakenError(path, package)
        self.links[path] = to

    def make_links(self) -> None:
        for path, to in self.links.items():
            (self.folder / path).symlink_to(to)
        for path in self.links:
            if not (self.folder / path).resolve().is_relative_to(self.folder.resolve()):
                raise PrimitiveError(
                    "an installed package links outside its environment"
                )
