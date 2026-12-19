"""The F10 notepad and ASCII sketchpad."""

from __future__ import annotations

import json

from prompt_toolkit.input import create_pipe_input

from conftest import load

F1 = "\x1bOP"
F2 = "\x1bOQ"
F10 = "\x1b[21~"
RIGHT = "\x1b[C"
DOWN = "\x1b[B"


def test_pad_notes_and_sketch_round_trip(tmp_path, screen):
    scratchpad = load("scratchpad")
    path = tmp_path / "pad.json"
    with create_pipe_input() as inp:
        pad = scratchpad.Scratchpad(path, input=inp, output=screen)
        inp.send_text("hello" + F2 + "tAB" + F10)
        pad.run(handle_sigint=False)
    assert pad.notes_area.text == "hello"
    assert "".join(pad.canvas[0]).startswith("AB")
    assert pad.view == "sketch"
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["notes"] == "hello"
    assert data["view"] == "sketch"
    assert data["canvas"][0].startswith("AB")

    with create_pipe_input() as inp2:
        loaded = scratchpad.Scratchpad(path, input=inp2, output=screen)
    assert loaded.notes_area.text == "hello"
    assert loaded.view == "sketch"
    assert "".join(loaded.canvas[0]).startswith("AB")


def test_pad_box_tool_and_undo_redo(tmp_path, screen):
    scratchpad = load("scratchpad")
    path = tmp_path / "pad.json"
    with create_pipe_input() as inp:
        pad = scratchpad.Scratchpad(path, input=inp, output=screen)
        inp.send_text(F2 + "r " + RIGHT * 2 + DOWN + " u" + F10)
        pad.run(handle_sigint=False)
    assert "".join(pad.canvas[0]).strip() == ""
    pad._redo()
    assert "".join(pad.canvas[0]).startswith("┌─┐")
    assert "".join(pad.canvas[1]).startswith("└─┘")


def test_pad_help_opens_and_closes(tmp_path, screen):
    scratchpad = load("scratchpad")
    path = tmp_path / "pad.json"
    with create_pipe_input() as inp:
        pad = scratchpad.Scratchpad(path, input=inp, output=screen)
        inp.send_text(F1 + F10)
        pad.run(handle_sigint=False)
    assert pad.show_help is True
    with create_pipe_input() as inp:
        pad = scratchpad.Scratchpad(path, input=inp, output=screen)
        inp.send_text(F1 + F1 + F10)
        pad.run(handle_sigint=False)
    assert pad.show_help is False
    assert pad.view == "notes"


def test_pad_default_path_honours_environment(monkeypatch, tmp_path):
    scratchpad = load("scratchpad")
    expected = tmp_path / "my-pad.json"
    monkeypatch.setenv("PTPYTHON_LENS_PAD_PATH", str(expected))
    assert scratchpad.default_pad_path() == expected
