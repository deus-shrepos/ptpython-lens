"""The F10 notepad and ASCII sketchpad."""

from __future__ import annotations

import io
import json

from prompt_toolkit.data_structures import Point, Size
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.mouse_events import MouseButton, MouseEvent, MouseEventType
from prompt_toolkit.output.vt100 import Vt100_Output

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


def _mouse_event(x, y, event_type, button=MouseButton.LEFT):
    return MouseEvent(
        position=Point(x=x, y=y),
        event_type=event_type,
        button=button,
        modifiers=frozenset(),
    )


def test_pad_mouse_draws_pen_and_box(tmp_path, screen):
    scratchpad = load("scratchpad")
    with create_pipe_input() as inp:
        pad = scratchpad.Scratchpad(tmp_path / "pad.json", input=inp, output=screen)
        assert pad.app.mouse_support() is True
        assert pad.tool == "pen"
        pad.view = "sketch"
        control = pad.sketch_control
        control.mouse_handler(_mouse_event(0, 0, MouseEventType.MOUSE_DOWN))
        control.mouse_handler(_mouse_event(2, 0, MouseEventType.MOUSE_MOVE))
        control.mouse_handler(_mouse_event(2, 0, MouseEventType.MOUSE_UP))
        assert "".join(pad.canvas[0]).startswith("───")

        pad._set_tool("box")
        control.mouse_handler(_mouse_event(0, 1, MouseEventType.MOUSE_DOWN))
        control.mouse_handler(_mouse_event(2, 2, MouseEventType.MOUSE_MOVE))
        control.mouse_handler(_mouse_event(2, 2, MouseEventType.MOUSE_UP))
        assert "".join(pad.canvas[1]).startswith("┌─┐")
        assert "".join(pad.canvas[2]).startswith("└─┘")


def test_pad_header_click_switches_view(tmp_path, screen):
    scratchpad = load("scratchpad")
    with create_pipe_input() as inp:
        pad = scratchpad.Scratchpad(tmp_path / "pad.json", input=inp, output=screen)
        x = len(scratchpad.HEADER_TITLE) + len(scratchpad.TAB_TEXT["notes"]) + 1
        pad.header_control.mouse_handler(_mouse_event(x, 0, MouseEventType.MOUSE_DOWN))
        assert pad.view == "sketch"


def test_pad_lost_mouse_release_cancels_drawing(tmp_path, screen):
    scratchpad = load("scratchpad")
    with create_pipe_input() as inp:
        pad = scratchpad.Scratchpad(tmp_path / "pad.json", input=inp, output=screen)
        pad.view = "sketch"
        control = pad.sketch_control
        control.mouse_handler(_mouse_event(0, 0, MouseEventType.MOUSE_DOWN))
        control.mouse_handler(_mouse_event(2, 0, MouseEventType.MOUSE_MOVE))
        # The release happens outside the sketch, so the next move arrives
        # without a button.  It must stop the stroke, not draw from the hover.
        control.mouse_handler(
            _mouse_event(4, 0, MouseEventType.MOUSE_MOVE, MouseButton.NONE),
        )
        assert pad._mouse_held is False
        row = "".join(pad.canvas[0])
        assert row.startswith("───")
        assert row[3:5] == "  "
        control.mouse_handler(
            _mouse_event(5, 0, MouseEventType.MOUSE_MOVE, MouseButton.NONE),
        )
        assert "".join(pad.canvas[0])[5] == " "


def test_pad_renders_rows_as_few_fragments(tmp_path, screen):
    scratchpad = load("scratchpad")
    with create_pipe_input() as inp:
        pad = scratchpad.Scratchpad(tmp_path / "pad.json", input=inp, output=screen)
        pad.view = "sketch"
        assert len(pad._sketch_fragments()) < 80


def test_pad_uses_button_drag_mouse_tracking():
    scratchpad = load("scratchpad")
    buf = io.StringIO()
    output = Vt100_Output(buf, lambda: Size(rows=40, columns=150), term="xterm")
    mouse_output = scratchpad._Vt100MouseOutput(output)
    mouse_output.enable_mouse_support()
    mouse_output.disable_mouse_support()
    output.flush()
    written = buf.getvalue()
    assert "\x1b[?1002h" in written
    assert "\x1b[?1003h" not in written
    assert "\x1b[?1002l" in written
