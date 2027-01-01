"""Where a Java, Kotlin or C# source declares the mains it could start at.
It is read from the text, since javac wants a public class's file named after
it and csc wants the type to start told, both before either has compiled."""

import functools
import re
from dataclasses import dataclass, field
from typing import NamedTuple

from exec.compile.shared import code_only

NAME = r"(?:[^\W\d]|\$)[\w$]*+"
DOTTED = rf"{NAME}(?:\s*+\.\s*+{NAME})*+"
JAVA = re.compile(
    r"[{};]|(?<![\w$.])(?:"
    r"(?P<word>(?:public|private|static)(?![\w$]))"
    rf"|package\s++(?P<package>{DOTTED})"
    rf"|(?:class|interface|enum|record)\s++(?P<type>{NAME})"
    r"|(?P<main>void\s++main\s*+\())"
)
KOTLIN = re.compile(
    r"[{}]|(?<![\w$.])(?:"
    r"(?P<word>@JvmStatic(?=(?:\s++(?:public|final|suspend))*+\s++fun\s++main\b))"
    rf"|package\s++(?P<package>{DOTTED})"
    r"|(?P<companion>companion\s++object)\b"
    rf"|(?:class|interface|object)\s++(?P<type>{NAME})"
    r"|(?P<main>fun\s++main\s*+\())"
)
CSHARP = re.compile(
    r"[{};]|(?<![\w@.])(?:"
    r"(?P<word>static(?!\w))"
    rf"|namespace\s++(?P<package>@?{DOTTED})(?=\s*+;)"
    rf"|namespace\s++(?P<namespace>@?{DOTTED})"
    rf"|(?:(?:record\s++)?(?:class|struct)|interface|record)\s++(?P<type>@?{DOTTED}))"
    r"|(?<!\w)(?P<main>(?:void|int|Task(?:\s*+<\s*+int\s*+>)?)\s++Main\s*+\()"
)
"""The tokens each language is read by: braces, what ends a declaration, the
modifiers that decide whether a main starts, and what is declared. Each takes
what it reads whole, so nothing is read twice."""


class Type(NamedTuple):
    """A type by its name and the type around it, so a source nested deep has
    no list of names for each main. A C# namespace is one too, of the same
    `depth` as what is around it."""

    name: str
    outer: Type | None
    depth: int

    def path(self, between: str) -> str:
        """Its name with those of the types around it, outermost first."""
        names: list[str] = []
        each: Type | None = self
        while each is not None:
            names.append(each.name)
            each = each.outer
        return between.join(reversed(names))


class Main(NamedTuple):
    """A main a source declares: the type it is in, and those of its modifiers
    that decide whether it starts."""

    within: Type | None
    words: frozenset[str]


@dataclass
class Declared:
    """What a source declares: its package, or the C# namespace that holds the
    whole file, its top-level types, each with whether it is public, and its
    mains."""

    package: str = ""
    types: dict[str, bool] = field(default_factory=dict)
    mains: list[Main] = field(default_factory=list)

    @property
    def in_no_type(self) -> bool:
        """Whether a main is outside any type."""
        return any(main.within is None for main in self.mains)

    def named(self, name: str) -> str:
        return f"{self.package}.{name}" if self.package else name


def outermost(mains: list[Main]) -> Type | None:
    """The type to start of those that hold `mains`: the one the fewest types
    are around, and of those the first. A main in a type of its own inside the
    one a program starts at is seldom the program's."""
    return min(
        (main.within for main in mains),
        key=lambda within: within.depth if within else 0,
        default=None,
    )


OTHER = Type("", None, 0)
"""What is around a main in a body that is no type's, as a function's, where
none starts."""


def body(opening: tuple[str, str] | None, within: Type | None) -> Type | None:
    """What a brace holds its mains in that opens the body of a declaration, by
    its kind and name."""
    if opening is None or within is OTHER:
        return OTHER
    kind, name = opening
    if kind == "companion":  # its static functions are the type's around it
        return within
    depth = within.depth if within else 0
    return Type(name, within, depth + (kind == "type"))


@functools.lru_cache(maxsize=1)
def declared(text: str, tokens: re.Pattern[str]) -> Declared:
    """What `text` declares, read once however often it is asked, each brace
    and main in the same time however deep it is."""
    found = Declared()
    around: list[Type | None] = []  # what was around each open brace
    within: Type | None = None
    opening: tuple[str, str] | None = None  # what the next brace opens
    words: set[str] = set()
    for match in tokens.finditer(code_only(text, "java")):
        kind = match.lastgroup
        if kind == "word":
            words.add(match.group())
            continue
        name = ""
        if kind is None:
            token = match.group()
            if token == "{":
                around.append(within)
                within = body(opening, within)
            elif token == "}" and around:
                within = around.pop()
        elif kind == "main":
            if within is not OTHER:
                found.mains.append(Main(within, frozenset(words)))
        else:
            name = re.sub(r"[\s@]", "", match[kind])
            if kind == "package":
                found.package = name
            elif kind == "type" and not around:
                found.types.setdefault(name, "public" in words)
        opening = (kind, name) if kind in ("type", "namespace", "companion") else None
        words.clear()
    return found
