"""What exec keeps of a program's standard error, on pipes the tests write."""

import os

import pytest

from exec.tail import KEPT, Tail


def after(*written: bytes) -> str:
    reading, writing = os.pipe()
    tail = Tail(reading)
    for each in written:
        left = memoryview(each)
        while left:
            left = left[os.write(writing, left) :]
    os.close(writing)
    return tail.text()


@pytest.mark.parametrize(
    ("written", "text"),
    [
        ((), ""),
        ((b"one\n", b"two\n"), "one\ntwo\n"),
        ((b"a\tb \xc3\xa9\n",), "a\tb é\n"),
        ((b"\xff\xfe ok \xc3",), "�� ok �"),
        ((b"\x1b[31mred\x00\x07\x7f\xc2\x9b",), "�[31mred����"),
        ((b" 10%\r 20%\r\ndone",), " 10%\n 20%\ndone"),
        ((b"x" * KEPT,), "x" * KEPT),
    ],
    ids=["nothing", "lines", "tab", "not-utf-8", "control", "returns", "all-of-it"],
)
def test_what_was_written_is_readable_text(
    written: tuple[bytes, ...], text: str
) -> None:
    """Bytes that are not UTF-8 and control characters are shown as one that
    stands for them, so the text is safe to keep and to show."""
    assert after(*written) == text


def test_only_the_end_is_kept_and_the_text_says_so() -> None:
    """The error a program ends with is what it writes last."""
    text = after(b"first\n" + b"x" * 200_000, b"\nValueError: the last line\n")
    head, _, rest = text.partition("\n")
    left_out = 6 + 200_000 + 27 - KEPT
    assert head == f"[the start was cut: {left_out} bytes left out]"
    assert len(rest) == KEPT
    assert rest.endswith("x\nValueError: the last line\n")


def test_a_character_the_cut_splits_is_left_out_whole() -> None:
    text = after("é".encode() * KEPT + b"!")
    head, _, rest = text.partition("\n")
    assert rest == "é" * (KEPT // 2 - 1) + "!"
    assert head == f"[the start was cut: {KEPT + 2} bytes left out]"
