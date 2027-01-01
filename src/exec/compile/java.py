"""Java and Kotlin: the class a source starts at, the name it is saved under,
the compilers' command lines, and the jar."""

import re
import shutil
import zipfile
from pathlib import Path, PurePosixPath

from exec.compile.environment import JAVA_LIBRARIES, Lock
from exec.compile.mains import JAVA, KOTLIN, NAME, Declared, Main, declared, outermost
from exec.compile.shared import (
    BINARY_LIMIT,
    CompileError,
    Sources,
    argument,
    code_only,
    plain_files,
)

JAVA_FILE_NAME_LIMIT = 200
"""The longest public class name, in bytes, the source is saved under; a longer
one could not name a file, so javac is left to refuse it as a compile error."""
KOTLIN_MAIN = re.compile(r"(?<![A-Za-z0-9_$.])fun\s++main\s*+\(")
KOTLIN_JVM_NAME = re.compile(r"@file\s*:\s*JvmName\s*\(")
KOTLIN_JVM_NAMED = re.compile(rf'@file\s*:\s*JvmName\s*\(\s*"({NAME})"\s*\)')
"""Found in the code, its comments and literals blanked, and read from the
text, where its name is."""
JAR_UNPACKED = 8 * BINARY_LIMIT
"""The most kotlinc's jar may hold unpacked, which exec reads to write the
jar again with its own manifest."""
MANIFEST = "META-INF/MANIFEST.MF"
MAIN_CLASS = re.compile(r"^Main-Class:[ \t]*(\S+)[ \t]*\r?$", re.M)
OUT_OF_MEMORY = 3
"""The exit code of a JVM that ran out of heap, under
`-XX:+ExitOnOutOfMemoryError`."""
JVM_THREADS = "-XX:ActiveProcessorCount=2"


def java_mains(source: Declared) -> list[Main]:
    """The mains a class could start at: the static ones, or where there is
    none the instance mains, which a helper's own method may only look like."""
    mains = [main for main in source.mains if "private" not in main.words]
    return [main for main in mains if "static" in main.words] or mains


def java_holds_main(text: str) -> int:
    """Surer of a static main (2) than of an instance one (1)."""
    mains = java_mains(declared(text, JAVA))
    return 1 + ("static" in mains[0].words) if mains else 0


def java_file_name(text: str) -> str:
    """The name the only file of a folder is compiled under: its public
    top-level type's, as javac requires. A file whose main is in no class is
    itself the class, which nothing inside may share its name with."""
    source = declared(text, JAVA)
    named = next((name for name, public in source.types.items() if public), "Main")
    if source.in_no_type:
        named = "Main_" if "Main" in source.types else "Main"
    return f"{named if len(named.encode()) <= JAVA_FILE_NAME_LIMIT else 'Main'}.java"


def java_class(text: str, name: str) -> str:
    """The class the jar runs: of those that hold a main, or of all when none
    does, the public one, the one named Main, or the outermost, and of those the
    first."""
    source = declared(text, JAVA)
    if source.in_no_type:
        return PurePosixPath(name).stem
    mains = java_mains(source)
    started = outermost(mains)
    if started and started.outer:
        return source.named(started.path("$"))
    within = (main.within for main in mains)
    held = {each.name: None for each in within if each and not each.outer}
    names = held or source.types or {"Main": None}
    public = (each for each, is_public in source.types.items() if is_public)
    chosen = (each for each in (*public, "Main", *names) if each in names)
    return source.named(next(chosen))


def kotlin_holds_main(text: str) -> bool:
    return KOTLIN_MAIN.search(code_only(text, "java")) is not None


def kotlin_class(text: str, name: str) -> str:
    """The class kotlinc compiles the file's top-level functions into, named
    as kotlinc names it, or the one whose `@JvmStatic` main the file declares
    when it has none at its top level."""
    source = declared(text, KOTLIN)
    static = outermost([main for main in source.mains if main.words])
    if static and not source.in_no_type:
        return source.named(static.path("$"))
    code = code_only(text, "java")
    named = KOTLIN_JVM_NAMED.search(text) if KOTLIN_JVM_NAME.search(code) else None
    if named:
        return source.named(named.group(1))
    stem = PurePosixPath(name).name.removesuffix(".kt")
    part = "".join(each if each.isalnum() else "_" for each in stem) or "_"
    if "a" <= part[0] <= "z":
        part = part[0].upper() + part[1:]
    return source.named(f"{part}Kt")


def class_path(lock: Lock) -> list[str]:
    jars = [f"{JAVA_LIBRARIES}/{jar['file_name']}" for jar in lock.maven]
    return ["-cp", ":".join(jars)] if jars else []


def compiler_heap(memory_mb: int) -> str:
    """Half the box's memory, the rest left for the JVM's own, so a large
    compile collects garbage rather than being killed at the box's limit."""
    return f"-J-Xmx{memory_mb // 2}m"


def command(sources: Sources, classes: str, lock: Lock, memory_mb: int) -> list[str]:
    return [
        "javac",
        compiler_heap(memory_mb),
        "-J-XX:+UseSerialGC",
        "-J-XX:TieredStopAtLevel=1",
        "-J-XX:-UsePerfData",
        f"-J{JVM_THREADS}",
        "-encoding",
        "UTF-8",
        "-proc:none",
        "-Xlint:none",
        "-XDsuppressNotes",
        *class_path(lock),
        "-d",
        classes,
        *map(argument, sources.sources),
    ]


def kotlin_command(sources: Sources, jar: str, lock: Lock, memory_mb: int) -> list[str]:
    return [
        "kotlinc",
        compiler_heap(memory_mb),
        f"-J{JVM_THREADS}",
        "-J-XX:+UseSerialGC",
        "-nowarn",
        *class_path(lock),
        "-d",
        jar,
        *map(argument, sources.sources),
    ]


def class_file(main_class: str) -> str:
    return main_class.replace(".", "/") + ".class"


def write_jar(files: list[tuple[str, Path]], binary: Path, main_class: str) -> None:
    manifest = f"Manifest-Version: 1.0\r\nMain-Class: {main_class}\r\n\r\n"
    with zipfile.ZipFile(binary, "w", zipfile.ZIP_DEFLATED) as jar:
        jar.writestr(MANIFEST, manifest)
        for name, path in files:
            jar.write(path, name)


def packed(out: Path, sources: Sources, target: Path) -> None:
    """Pack the classes javac wrote into a jar that runs the entry's class."""
    main_class = sources.main_class or "Main"
    classes = plain_files(out / "classes")
    if class_file(main_class) not in dict(classes):
        raise CompileError(f"javac wrote no class {main_class} to run")
    write_jar(classes, target, main_class)


def kotlin_packed(jar: Path, sources: Sources) -> None:
    """Write the jar kotlinc wrote again with a manifest naming the entry's
    class: kotlinc names a class itself only when one file holds main."""
    main_class = sources.main_class or "MainKt"
    written = jar.with_name(f"{jar.name}.partial")
    with zipfile.ZipFile(jar) as kotlinc:
        listed = [each for each in kotlinc.infolist() if each.filename != MANIFEST]
        if class_file(main_class) not in {each.filename for each in listed}:
            entry = PurePosixPath(sources.entry).name
            missing = f"no class {main_class} to run"
            raise CompileError(
                f"{missing}; declare fun main at the top level of {entry}"
            )
        if sum(each.file_size for each in listed) > JAR_UNPACKED:
            raise CompileError("the compiled classes are larger than 256 MB")
        manifest = f"Manifest-Version: 1.0\r\nMain-Class: {main_class}\r\n\r\n"
        with zipfile.ZipFile(written, "x", zipfile.ZIP_DEFLATED) as out:
            out.writestr(MANIFEST, manifest)
            for each in listed:
                with kotlinc.open(each) as source, out.open(each.filename, "w") as sink:
                    shutil.copyfileobj(source, sink)
    written.replace(jar)


def jar_main_class(path: Path) -> str | None:
    with zipfile.ZipFile(path) as jar:
        try:
            manifest = jar.read(MANIFEST).decode("utf-8", "replace")
        except KeyError:
            return None
    found = MAIN_CLASS.search(manifest)
    return found.group(1) if found else None
