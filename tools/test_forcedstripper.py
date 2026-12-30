import io
import sys
from pathlib import Path

import pytest
import srt

import forcedstripper


def write(path, *subs):
    def time(ms):
        return srt.timedelta(milliseconds=ms)
    Path(path).write_text(srt.compose(srt.Subtitle(None, time(a), time(b), t) for a, b, t in subs), encoding="utf-8")


@pytest.fixture
def strip(monkeypatch, tmp_path):
    """Run the tool on full.srt and forced.srt, typing each of `answers`."""
    monkeypatch.chdir(tmp_path)
    def run(*answers):
        monkeypatch.setattr(sys, "argv", ["forcedstripper", "full.srt", "forced.srt", "out.srt"])
        monkeypatch.setattr(sys, "stdin", io.StringIO("".join(a + "\n" for a in answers)))
        forcedstripper.main()
        if Path("out.srt").exists():
            return [(int(s.start.total_seconds() * 1000), s.content) for s in srt.parse(Path("out.srt").read_text(encoding="utf-8"))]
    return run


def test_matching_line_is_removed_ignoring_tags_and_case(strip):
    write("full.srt", (0, 900, "Hi"), (1000, 2000, "Sign text"), (3000, 4000, "Bye"))
    write("forced.srt", (1000, 2000, "<i>SIGN  text</i>"))
    assert strip("y") == [(0, "Hi"), (3000, "Bye")]


@pytest.mark.parametrize("answer, expected", [("f", []), ("u", [(2001, "Dialogue")])])
def test_mismatch_asks(strip, answer, expected):
    write("full.srt", (1500, 4000, "Dialogue"))
    write("forced.srt", (1000, 2000, "Sign"))
    assert strip("what?", answer, "y") == expected


@pytest.mark.parametrize("answers, start", [(["a"], 2001), (["k"], 1500), (["m", "nope", "50"], 2050), (["d"], None)])
def test_short_leftover_asks(strip, answers, start):
    write("full.srt", (1500, 2300, "Dialogue"))
    write("forced.srt", (1000, 2000, "Sign"))
    assert strip("u", *answers, "y") == ([] if start is None else [(start, "Dialogue")])


def test_nothing_is_written_without_confirmation(strip):
    write("full.srt", (0, 900, "Hi"))
    write("forced.srt", (0, 900, "Hi"))
    assert strip("n") is None


def test_closed_input_exits(strip):
    write("full.srt", (1500, 4000, "Dialogue"))
    write("forced.srt", (1000, 2000, "Sign"))
    with pytest.raises(SystemExit):
        strip()
