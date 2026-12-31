"""What exec keeps of a program's standard error, on pipes the tests write."""

import os
import re

import pytest

from exec.excerpt import KEPT, START, Excerpt


def after(*written: bytes) -> str:
    reading, writing = os.pipe()
    excerpt = Excerpt(reading)
    for each in written:
        left = memoryview(each)
        while left:
            left = left[os.write(writing, left) :]
    os.close(writing)
    return excerpt.text()


def parts(text: str) -> tuple[str, int, str]:
    """The start, how many bytes are said to be left out, and the end."""
    [said] = re.finditer(r"^\[(\d+) bytes left out\]\n", text, re.MULTILINE)
    return text[: said.start()], int(said[1]), text[said.end() :]


@pytest.mark.parametrize(
    ("written", "text"),
    [
        ((), ""),
        ((b"one\n", b"two\n"), "one\ntwo\n"),
        ((b"a\tb \xc3\xa9\n",), "a\tb é\n"),
        ((b"\xff\xfe ok \xc3",), "�� ok �"),
        ((b"\x1b[31mred\x00\x07\x7f\xc2\x9b",), "�[31mred����"),
        ((b" 10%\r 20%\r\ndone",), " 10%\n 20%\ndone"),
        (("a\u202a\u202eb\u2066\u2069c\u200dd".encode(),), "a��b��c\u200dd"),
        ((b"x" * KEPT,), "x" * KEPT),
    ],
    ids=[
        "nothing",
        "lines",
        "tab",
        "not-utf-8",
        "control",
        "returns",
        "direction",
        "all-of-it",
    ],
)
def test_what_was_written_is_readable_text(
    written: tuple[bytes, ...], text: str
) -> None:
    """Bytes that are not UTF-8 and control characters are shown as one that
    stands for them, so the text is safe to keep and to show."""
    assert after(*written) == text


def test_the_start_and_the_end_are_kept_with_a_line_that_says_what_is_not() -> None:
    """Some runtimes name the error first and trace it after, others last."""
    text = after(b"Overflow\n" + b"x" * 200_000, b"\nValueError: the last line\n")
    start, said, end = parts(text)
    assert start == "Overflow\n" + "x" * (START - 9) + "\n"
    assert end == "x" * (KEPT - START - 27) + "\nValueError: the last line\n"
    assert said == 9 + 200_000 + 27 - KEPT


def test_a_cut_falls_at_the_end_of_a_line_when_one_is_near() -> None:
    lines = [f"at frame {n}\n" for n in range(10_000)]
    written = "".join(lines)
    start, said, end = parts(after(written.encode()))
    assert written.startswith(start) and start.endswith("\n")
    assert written.endswith(end) and end.startswith("at frame ")
    assert START - 20 < len(start) <= START
    assert KEPT - START - 20 < len(end) <= KEPT - START
    assert said == len(written) - len(start) - len(end)


@pytest.mark.parametrize("shift", range(4))
@pytest.mark.parametrize("character", ["é", "語", "🦄"])
def test_a_cut_falls_between_characters(character: str, shift: int) -> None:
    written = "!" * shift + character * 5000 + "." * shift
    start, said, end = parts(after(written.encode()))
    assert start == "!" * shift + character * start.count(character) + "\n"
    assert end == character * end.count(character) + "." * shift
    kept = len(start.encode()) - 1 + len(end.encode())
    assert KEPT - 6 <= kept <= KEPT
    assert said == len(written.encode()) - kept


@pytest.mark.parametrize("over", [0, 1, 2])
@pytest.mark.parametrize("each", [1, 7, START, KEPT, 3 * KEPT])
def test_how_it_is_written_changes_nothing(over: int, each: int) -> None:
    written = (b"0123456789" * KEPT)[: KEPT + over]
    text = after(*(written[at : at + each] for at in range(0, len(written), each)))
    if not over:
        assert text == written.decode()
        return
    start, said, end = parts(text)
    assert (start, end) == (
        written[:START].decode() + "\n",
        written[START + over :].decode(),
    )
    assert said == over
