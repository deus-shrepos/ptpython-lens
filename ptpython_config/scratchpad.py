"""A persistent notepad and ASCII sketchpad opened from the REPL with F10.

The pad is a small full-screen prompt_toolkit application.  Notes are edited
with a normal multiline TextArea; the sketch tab is a keyboard and mouse canvas
with pen, line, box, arrow, text, erase, undo/redo and pan-by-cursor support.
Both live in one JSON file so a quick architecture sketch and its notes stay
together.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from prompt_toolkit.application import Application
from prompt_toolkit.filters import Condition
from prompt_toolkit.formatted_text import StyleAndTextTuples
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.keys import Keys
from prompt_toolkit.layout import (
    ConditionalContainer,
    FormattedTextControl,
    HSplit,
    Layout,
    Window,
)
from prompt_toolkit.mouse_events import MouseButton, MouseEventType
from prompt_toolkit.output.vt100 import Vt100_Output
from prompt_toolkit.styles import Style
from prompt_toolkit.widgets import TextArea

CANVAS_WIDTH = 120
CANVAS_HEIGHT = 30
MAX_CANVAS_WIDTH = 300
MAX_CANVAS_HEIGHT = 120
MAX_UNDO = 80
BRUSHES = ("auto", "#", "•", "*", "+", "─", "│", "╱", "╲")

TOOL_NAMES = {
    "select": "select",
    "pen": "pen",
    "line": "line",
    "box": "box",
    "arrow": "arrow",
    "text": "text",
    "erase": "erase",
}

STYLE = Style.from_dict({
    "pad.header": "reverse",
    "pad.title": "bold",
    "pad.tab": "#888888",
    "pad.tab.active": "#ffd75f bold",
    "pad.status": "#b0b0b0",
    "pad.footer": "#888888",
    "pad.dirty": "#ffaf5f",
    "pad.cursor": "reverse",
})

HEADER_TITLE = " Lens pad "
TAB_TEXT = {"notes": " Notes ", "sketch": " Sketch "}


class _HeaderControl(FormattedTextControl):
    def __init__(self, pad: "Scratchpad") -> None:
        super().__init__(pad._header, focusable=False)
        self.pad = pad

    def mouse_handler(self, mouse_event):
        return self.pad._handle_header_mouse(mouse_event)


class _SketchControl(FormattedTextControl):
    def __init__(self, pad: "Scratchpad") -> None:
        super().__init__(pad._sketch_fragments, focusable=True, show_cursor=False)
        self.pad = pad

    def mouse_handler(self, mouse_event):
        return self.pad._handle_mouse(mouse_event)


class _Vt100MouseOutput:
    """Keep mouse-motion tracking limited to button-down drag.

    prompt_toolkit enables mode 1003 (all mouse motion) by default.  In a
    drawing pad that means every hover generates an event; 1002 keeps clicks
    and drags while avoiding that constant background work.
    """

    def __init__(self, output: Vt100_Output) -> None:
        self._output = output

    def enable_mouse_support(self) -> None:
        for sequence in ("\x1b[?1000h", "\x1b[?1002h",
                         "\x1b[?1015h", "\x1b[?1006h"):
            self._output.write_raw(sequence)

    def disable_mouse_support(self) -> None:
        for sequence in ("\x1b[?1000l", "\x1b[?1002l", "\x1b[?1015l",
                         "\x1b[?1006l", "\x1b[?1003l"):
            self._output.write_raw(sequence)

    def __getattr__(self, name):
        return getattr(self._output, name)


def default_pad_path() -> Path:
    """Where the persistent pad lives for this user."""
    configured = os.environ.get("PTPYTHON_LENS_PAD_PATH")
    if configured:
        return Path(configured).expanduser()
    if os.name == "nt":
        root = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    else:
        root = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")
    return root / "ptpython-lens" / "pad.json"


def _fit(text: str, width: int) -> str:
    if width <= 0:
        return ""
    if len(text) <= width:
        return text
    if width == 1:
        return "…"
    return text[: width - 1] + "…"


def _help_text(path: Path) -> str:
    return f"""Lens pad — notes and sketch

Notes
  Type normally.  Ctrl-S / F5 saves.  F10 saves and closes.  F2 opens Sketch.

Sketch
  The pen is the starting tool; press v to move without drawing.
  Arrow keys move the cursor; in pen mode moving also draws.
  Mouse        Left-drag draws with the current pen/erase/line/box/arrow tool.
  Click the Notes or Sketch tab to switch views.
  p  pen       Move to draw with the current brush.
  l  line      Space sets the first point; move and Space draws.
  r  box       Two corners, each set with Space.
  a  arrow     Like line, with an arrowhead at the second point.
  t  text      Type labels; Backspace, Enter and arrows work; Esc leaves text.
  e  erase     Move to erase cells.
  v  select    Move without drawing.
  Space        Set/draw the active line, box or arrow.
  u / y        Undo / redo.
  [ / ]        Cycle the pen brush (auto draws line characters).
  Ctrl-L       Clear the sketch; undo restores it.
  F1           Toggle this help.
  F2           Switch Notes / Sketch.
  F5           Save now.
  F10          Save and close the pad.
  Esc          Cancel a shape or leave a tool; in select mode it closes the pad.

The sketch has a fixed {CANVAS_WIDTH}×{CANVAS_HEIGHT} canvas.  If the terminal is
smaller, the view follows the cursor.  Notes and the canvas are saved together
at:

  {path}
"""


class Scratchpad:
    """Small notepad + ASCII sketch canvas, usable as a standalone app."""

    def __init__(self, path: str | os.PathLike | None = None,
                 input=None, output=None) -> None:
        self.path = Path(path).expanduser() if path is not None else default_pad_path()
        if isinstance(output, Vt100_Output):
            output = _Vt100MouseOutput(output)
        self.canvas_width = CANVAS_WIDTH
        self.canvas_height = CANVAS_HEIGHT
        self.canvas: list[list[str]] = [
            [" "] * self.canvas_width for _ in range(self.canvas_height)
        ]
        self.notes_text = ""
        self.view = "notes"
        self.tool = "pen"
        self.brush_index = 0
        self.cursor_x = 0
        self.cursor_y = 0
        self.scroll_x = 0
        self.scroll_y = 0
        self.shape_start: tuple[int, int] | None = None
        self.undo: list[list[list[str]]] = []
        self.redo: list[list[list[str]]] = []
        self._stroke_open = False
        self._mouse_held = False
        self._mouse_last: tuple[int, int] | None = None
        self._mouse_tool: str | None = None
        self.dirty = False
        self.show_help = False
        self.message = ""
        self._load()

        self.notes_area = TextArea(
            text=self.notes_text,
            multiline=True,
            wrap_lines=True,
            line_numbers=True,
            scrollbar=True,
            focusable=True,
            name="pad-notes",
        )
        self.notes_area.buffer.on_text_changed += self._notes_changed
        self.help_area = TextArea(
            text=_help_text(self.path),
            multiline=True,
            read_only=True,
            wrap_lines=True,
            line_numbers=False,
            scrollbar=True,
            focusable=True,
            name="pad-help",
        )
        self.header_control = _HeaderControl(self)
        self.sketch_control = _SketchControl(self)
        self.sketch_window = Window(self.sketch_control, wrap_lines=False)
        self._key_bindings = self._create_key_bindings()
        self.app: Application[None] = Application(
            layout=self._create_layout(),
            key_bindings=self._key_bindings,
            style=STYLE,
            full_screen=True,
            mouse_support=True,
            min_redraw_interval=0.02,
            input=input,
            output=output,
        )

    # ------------------------------------------------------------- persistence

    def _load(self) -> None:
        if not self.path.exists():
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except Exception as exc:
            self.message = f"could not read pad: {type(exc).__name__}: {exc}"
            return
        if not isinstance(data, dict):
            self.message = "could not read pad: expected a JSON object"
            return
        notes = data.get("notes")
        if isinstance(notes, str):
            self.notes_text = notes
        view = data.get("view")
        if view in ("notes", "sketch"):
            self.view = view
        brush = data.get("brush")
        if isinstance(brush, int) and 0 <= brush < len(BRUSHES):
            self.brush_index = brush

        rows = data.get("canvas")
        if isinstance(rows, list):
            width = data.get("width")
            height = data.get("height")
            if not isinstance(width, int) or width < 1:
                width = max((len(row) for row in rows if isinstance(row, str)),
                            default=CANVAS_WIDTH)
            if not isinstance(height, int) or height < 1:
                height = len(rows) or CANVAS_HEIGHT
            width = min(max(width, 20), MAX_CANVAS_WIDTH)
            height = min(max(height, 5), MAX_CANVAS_HEIGHT)
            self.canvas_width = width
            self.canvas_height = height
            self.canvas = [[" "] * width for _ in range(height)]
            for y, row in enumerate(rows[:height]):
                if isinstance(row, str):
                    for x, char in enumerate(row[:width]):
                        self.canvas[y][x] = char

    def save(self) -> bool:
        """Persist notes and sketch.  Errors are reported in the footer."""
        data = {
            "version": 1,
            "notes": self.notes_area.text if hasattr(self, "notes_area") else self.notes_text,
            "width": self.canvas_width,
            "height": self.canvas_height,
            "canvas": ["".join(row) for row in self.canvas],
            "view": self.view,
            "brush": self.brush_index,
        }
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.path.with_name(self.path.name + ".tmp")
            temporary.write_text(
                json.dumps(data, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            os.replace(temporary, self.path)
            self.dirty = False
            self.message = f"saved {self.path.name}"
            return True
        except Exception as exc:
            self.message = f"save failed: {type(exc).__name__}: {exc}"
            return False

    # --------------------------------------------------------------- lifecycle

    async def run_async(self, **kwargs):
        try:
            return await self.app.run_async(**kwargs)
        finally:
            self.save()

    def run(self, **kwargs):
        try:
            return self.app.run(**kwargs)
        finally:
            self.save()

    def _notes_changed(self, sender=None) -> None:
        self.dirty = True

    def _focus_current(self) -> None:
        if self.show_help:
            self.app.layout.focus(self.help_area)
        elif self.view == "sketch":
            self.app.layout.focus(self.sketch_window)
        else:
            self.app.layout.focus(self.notes_area)

    def _invalidate(self) -> None:
        app = getattr(self, "app", None)
        if app is not None:
            try:
                app.invalidate()
            except Exception:
                pass

    def _cancel_mouse(self) -> None:
        self._mouse_held = False
        self._mouse_last = None
        self._mouse_tool = None

    def _switch_view(self, view: str) -> None:
        self.show_help = False
        self.view = view
        self.shape_start = None
        self._stroke_open = False
        self._cancel_mouse()
        self._focus_current()
        self._invalidate()

    def _handle_header_mouse(self, mouse_event):
        if mouse_event.event_type in (MouseEventType.MOUSE_UP,
                                      MouseEventType.MOUSE_MOVE):
            self._cancel_mouse()
            return NotImplemented
        if (mouse_event.event_type != MouseEventType.MOUSE_DOWN
                or mouse_event.button != MouseButton.LEFT):
            return NotImplemented
        x = mouse_event.position.x
        offset = len(HEADER_TITLE)
        for name in ("notes", "sketch"):
            width = len(TAB_TEXT[name])
            if offset <= x < offset + width:
                self._switch_view(name)
                return None
            offset += width
        return NotImplemented

    def _mouse_point(self, mouse_event) -> tuple[int, int]:
        x = self.scroll_x + mouse_event.position.x
        y = self.scroll_y + mouse_event.position.y
        return (
            min(max(x, 0), self.canvas_width - 1),
            min(max(y, 0), self.canvas_height - 1),
        )

    def _handle_mouse(self, mouse_event):
        if self.show_help or self.view != "sketch":
            return NotImplemented
        event_type = mouse_event.event_type
        if event_type == MouseEventType.MOUSE_DOWN:
            if mouse_event.button != MouseButton.LEFT:
                return NotImplemented
            x, y = self._mouse_point(mouse_event)
            self.app.layout.focus(self.sketch_window)
            self._cancel_mouse()
            self._mouse_held = True
            self._mouse_tool = self.tool
            self._mouse_last = (x, y)
            self._set_cursor(x, y)
            if self.tool in ("pen", "erase"):
                self._push_undo()
                self._stroke_open = True
                self._draw_segment(
                    self.canvas, (x, y), (x, y),
                    self._brush_char if self.tool == "pen" else " ",
                )
                self.dirty = True
                self.message = ""
            elif self.tool in ("line", "box", "arrow"):
                self.shape_start = (x, y)
                self._stroke_open = False
                self.message = "drag to draw; release to finish"
            self._invalidate()
            return None
        if event_type == MouseEventType.MOUSE_MOVE:
            if not self._mouse_held:
                return NotImplemented
            if mouse_event.button != MouseButton.LEFT:
                # The release happened outside this window, so the button-up
                # never reached us.  Stop drawing instead of treating every
                # later hover as a drag.
                self.shape_start = None
                self._stroke_open = False
                self._cancel_mouse()
                self._invalidate()
                return NotImplemented
            x, y = self._mouse_point(mouse_event)
            if self._mouse_tool in ("pen", "erase") and self._mouse_last is not None:
                self._draw_segment(
                    self.canvas, self._mouse_last, (x, y),
                    self._brush_char if self._mouse_tool == "pen" else " ",
                )
                self.dirty = True
                self.message = ""
            self._mouse_last = (x, y)
            self._set_cursor(x, y)
            self._invalidate()
            return None
        if event_type == MouseEventType.MOUSE_UP:
            if not self._mouse_held:
                return NotImplemented
            x, y = self._mouse_point(mouse_event)
            self._set_cursor(x, y)
            if (self._mouse_tool in ("line", "box", "arrow")
                    and self.shape_start is not None):
                self._shape_space()
            elif self._mouse_tool in ("pen", "erase"):
                self._stroke_open = False
            self._cancel_mouse()
            self._invalidate()
            return None
        return NotImplemented

    # ------------------------------------------------------------------- layout

    def _create_layout(self) -> Layout:
        notes_view = Condition(lambda: not self.show_help and self.view == "notes")
        sketch_view = Condition(lambda: not self.show_help and self.view == "sketch")
        help_view = Condition(lambda: self.show_help)
        focused = (self.help_area if self.show_help else
                   self.sketch_window if self.view == "sketch" else self.notes_area)
        return Layout(
            HSplit([
                Window(self.header_control, height=1, style="class:pad.header"),
                HSplit([
                    ConditionalContainer(self.notes_area, filter=notes_view),
                    ConditionalContainer(self.sketch_window, filter=sketch_view),
                    ConditionalContainer(self.help_area, filter=help_view),
                ]),
                Window(FormattedTextControl(self._status_line), height=1,
                       style="class:pad.footer"),
                Window(FormattedTextControl(self._key_line), height=1,
                       style="class:pad.footer"),
            ]),
            focused_element=focused,
        )

    def _header(self) -> StyleAndTextTuples:
        parts: StyleAndTextTuples = [("class:pad.title", HEADER_TITLE)]
        for name in ("notes", "sketch"):
            active = self.view == name and not self.show_help
            parts.append(("class:pad.tab.active" if active else "class:pad.tab",
                          TAB_TEXT[name]))
        if self.show_help:
            parts.append(("class:pad.tab.active", " Help "))
        if self.dirty:
            parts.append(("class:pad.dirty", "  ● unsaved"))
        return parts

    def _status_line(self) -> StyleAndTextTuples:
        width = self.app.output.get_size().columns
        if self.show_help:
            text = " Help — F1/Esc closes; arrows and PgUp/PgDn scroll "
        elif self.view == "notes":
            lines = self.notes_area.text.count("\n") + 1
            text = f" Notes · {lines} line{'s' if lines != 1 else ''} · {self.path}"
        else:
            brush = "auto" if self.brush_index == 0 else self._brush_char
            text = (
                f" Sketch · {TOOL_NAMES.get(self.tool, self.tool)} · brush {brush}"
                f" · cursor {self.cursor_x + 1},{self.cursor_y + 1}"
                f" · {self.canvas_width}×{self.canvas_height}"
            )
            if self.message:
                text += f" · {self.message}"
        return [("class:pad.status", _fit(text, width))]

    def _key_line(self) -> StyleAndTextTuples:
        width = self.app.output.get_size().columns
        if self.show_help:
            text = " F1/Esc close help   F10 close pad"
        elif self.view == "notes":
            text = " F1 help   F2 sketch   F5 save   F10 save + close"
        else:
            long = {
                "select": (" arrows move  p pen  l line  r box  a arrow  t text"
                           "  e erase  u undo  [ ] brush  F1 help  F2 notes  F10 close"),
                "pen": (" arrows draw  v select  [ ] brush  u undo"
                        "  F1 help  F2 notes  F10 close"),
                "erase": " arrows erase  v select  u undo  F1 help  F2 notes  F10 close",
                "line": " arrows move  Space start/draw  Esc cancel  u undo  F1 help  F2 notes  F10 close",
                "box": " arrows move  Space start/draw  Esc cancel  u undo  F1 help  F2 notes  F10 close",
                "arrow": " arrows move  Space start/draw  Esc cancel  u undo  F1 help  F2 notes  F10 close",
                "text": (" type text  Backspace  Enter  arrows move  Esc select"
                         "  F2 notes  F10 close"),
            }.get(self.tool, "")
            short = {
                "select": " arrows move  p/l/r/a/t/e tools  u undo  F1 help  F2 notes  F10 close",
                "pen": " arrows draw  v select  u undo  F1 help  F2 notes  F10 close",
                "erase": " arrows erase  v select  u undo  F1 help  F2 notes  F10 close",
                "line": " arrows move  Space draw  Esc cancel  u undo  F1 help  F2 notes  F10 close",
                "box": " arrows move  Space draw  Esc cancel  u undo  F1 help  F2 notes  F10 close",
                "arrow": " arrows move  Space draw  Esc cancel  u undo  F1 help  F2 notes  F10 close",
                "text": " type text  Esc select  F2 notes  F10 close",
            }.get(self.tool, "")
            text = long if len(long) <= width else short
        return [("class:pad.footer", _fit(text, width))]

    # ------------------------------------------------------------------ drawing

    @property
    def _brush_char(self) -> str:
        return BRUSHES[self.brush_index]

    def _set_tool(self, tool: str) -> None:
        self.tool = tool
        self.shape_start = None
        self._stroke_open = False
        self._cancel_mouse()
        self.message = f"{TOOL_NAMES.get(tool, tool)} tool"

    def _set_cursor(self, x: int, y: int) -> None:
        self.cursor_x = min(max(x, 0), self.canvas_width - 1)
        self.cursor_y = min(max(y, 0), self.canvas_height - 1)

    def _move_cursor(self, dx: int, dy: int) -> None:
        old = (self.cursor_x, self.cursor_y)
        new = (
            min(max(old[0] + dx, 0), self.canvas_width - 1),
            min(max(old[1] + dy, 0), self.canvas_height - 1),
        )
        if self.tool in ("pen", "erase") and new != old:
            if not self._stroke_open:
                self._push_undo()
                self._stroke_open = True
            self._draw_segment(self.canvas, old, new,
                               self._brush_char if self.tool == "pen" else " ")
            self.dirty = True
            self.message = ""
        self.cursor_x, self.cursor_y = new

    @staticmethod
    def _line_points(x1: int, y1: int, x2: int, y2: int):
        dx = abs(x2 - x1)
        sx = 1 if x1 < x2 else -1
        dy = -abs(y2 - y1)
        sy = 1 if y1 < y2 else -1
        error = dx + dy
        while True:
            yield x1, y1
            if x1 == x2 and y1 == y2:
                return
            doubled = 2 * error
            if doubled >= dy:
                error += dy
                x1 += sx
            if doubled <= dx:
                error += dx
                y1 += sy

    @staticmethod
    def _line_char(dx: int, dy: int) -> str:
        adx, ady = abs(dx), abs(dy)
        if dx == 0 and dy == 0:
            return "•"
        if ady == 0:
            return "─"
        if adx == 0:
            return "│"
        if adx >= ady * 2:
            return "─"
        if ady >= adx * 2:
            return "│"
        return "╲" if dx * dy > 0 else "╱"

    @staticmethod
    def _arrow_char(dx: int, dy: int) -> str:
        adx, ady = abs(dx), abs(dy)
        if adx >= ady * 2:
            return "▶" if dx >= 0 else "◀"
        if ady >= adx * 2:
            return "▼" if dy >= 0 else "▲"
        if dx >= 0 and dy >= 0:
            return "↘"
        if dx >= 0 and dy < 0:
            return "↗"
        if dx < 0 and dy >= 0:
            return "↙"
        return "↖"

    def _put(self, grid: list[list[str]], x: int, y: int, char: str) -> None:
        if 0 <= y < self.canvas_height and 0 <= x < self.canvas_width:
            grid[y][x] = char

    def _draw_segment(self, grid: list[list[str]], start: tuple[int, int],
                      end: tuple[int, int], char: str) -> None:
        dx, dy = end[0] - start[0], end[1] - start[1]
        stroke = self._line_char(dx, dy) if char == "auto" else char
        for x, y in self._line_points(start[0], start[1], end[0], end[1]):
            self._put(grid, x, y, stroke)

    def _draw_box(self, grid: list[list[str]], start: tuple[int, int],
                  end: tuple[int, int]) -> None:
        x1, x2 = sorted((start[0], end[0]))
        y1, y2 = sorted((start[1], end[1]))
        if x1 == x2 and y1 == y2:
            self._put(grid, x1, y1, "•")
            return
        if y1 == y2:
            self._draw_segment(grid, (x1, y1), (x2, y2), "auto")
            return
        if x1 == x2:
            self._draw_segment(grid, (x1, y1), (x1, y2), "auto")
            return
        for x in range(x1 + 1, x2):
            self._put(grid, x, y1, "─")
            self._put(grid, x, y2, "─")
        for y in range(y1 + 1, y2):
            self._put(grid, x1, y, "│")
            self._put(grid, x2, y, "│")
        self._put(grid, x1, y1, "┌")
        self._put(grid, x2, y1, "┐")
        self._put(grid, x1, y2, "└")
        self._put(grid, x2, y2, "┘")

    def _draw_arrow(self, grid: list[list[str]], start: tuple[int, int],
                    end: tuple[int, int]) -> None:
        x1, y1 = start
        x2, y2 = end
        if start == end:
            self._put(grid, x1, y1, "•")
            return
        for x, y in self._line_points(x1, y1, x2, y2):
            self._put(grid, x, y, self._line_char(x2 - x1, y2 - y1))
        self._put(grid, x2, y2, self._arrow_char(x2 - x1, y2 - y1))

    def _draw_shape(self, grid: list[list[str]], start: tuple[int, int],
                    end: tuple[int, int], tool: str) -> None:
        if tool == "line":
            self._draw_segment(grid, start, end, "auto")
        elif tool == "box":
            self._draw_box(grid, start, end)
        elif tool == "arrow":
            self._draw_arrow(grid, start, end)

    def _shape_space(self) -> None:
        if self.shape_start is None:
            self.shape_start = (self.cursor_x, self.cursor_y)
            self.message = "start set; move and Space to draw"
            return
        self._push_undo()
        self._draw_shape(self.canvas, self.shape_start,
                         (self.cursor_x, self.cursor_y), self.tool)
        self.shape_start = None
        self._stroke_open = False
        self.dirty = True
        self.message = ""

    def _preview_canvas(self) -> list[list[str]]:
        if self.shape_start is None or self.tool not in ("line", "box", "arrow"):
            return self.canvas
        grid = [row[:] for row in self.canvas]
        self._draw_shape(grid, self.shape_start,
                         (self.cursor_x, self.cursor_y), self.tool)
        return grid

    def _clear_sketch(self) -> None:
        if not any(char != " " for row in self.canvas for char in row):
            return
        self._push_undo()
        self.canvas = [[" "] * self.canvas_width for _ in range(self.canvas_height)]
        self.shape_start = None
        self._stroke_open = False
        self._cancel_mouse()
        self.dirty = True
        self.message = "sketch cleared (undo restores it)"

    def _snapshot(self) -> list[list[str]]:
        return [row[:] for row in self.canvas]

    def _push_undo(self) -> None:
        self.undo.append(self._snapshot())
        if len(self.undo) > MAX_UNDO:
            del self.undo[0]
        self.redo.clear()
        self.dirty = True

    def _undo(self) -> None:
        if not self.undo:
            self.message = "nothing to undo"
            return
        self.redo.append(self._snapshot())
        self.canvas = self.undo.pop()
        self.shape_start = None
        self._stroke_open = False
        self._cancel_mouse()
        self.dirty = True
        self.message = "undo"

    def _redo(self) -> None:
        if not self.redo:
            self.message = "nothing to redo"
            return
        self.undo.append(self._snapshot())
        self.canvas = self.redo.pop()
        self.shape_start = None
        self._stroke_open = False
        self._cancel_mouse()
        self.dirty = True
        self.message = "redo"

    def _cycle_brush(self, delta: int) -> None:
        self.brush_index = (self.brush_index + delta) % len(BRUSHES)
        self.message = "auto line brush" if self.brush_index == 0 else f"brush {self._brush_char}"

    # -------------------------------------------------------------- sketch text

    def _text_key(self, key, data: str) -> None:
        if key == Keys.Left:
            self._set_cursor(self.cursor_x - 1, self.cursor_y)
            return
        if key == Keys.Right:
            self._set_cursor(self.cursor_x + 1, self.cursor_y)
            return
        if key == Keys.Up:
            self._set_cursor(self.cursor_x, self.cursor_y - 1)
            return
        if key == Keys.Down:
            self._set_cursor(self.cursor_x, self.cursor_y + 1)
            return
        if key == Keys.Home:
            self.cursor_x = 0
            return
        if key == Keys.End:
            self.cursor_x = self.canvas_width - 1
            return
        if key == Keys.Backspace:
            self._push_undo()
            if self.cursor_x > 0:
                self.cursor_x -= 1
            elif self.cursor_y > 0:
                self.cursor_y -= 1
                self.cursor_x = self.canvas_width - 1
            self._put(self.canvas, self.cursor_x, self.cursor_y, " ")
            self.dirty = True
            return
        if key == Keys.Delete:
            self._push_undo()
            self._put(self.canvas, self.cursor_x, self.cursor_y, " ")
            self.dirty = True
            return
        if key == Keys.Enter:
            self.cursor_x = 0
            self.cursor_y = min(self.cursor_y + 1, self.canvas_height - 1)
            return
        if key == Keys.Tab:
            data = "    "
        if not data or not data.isprintable():
            return
        self._push_undo()
        for char in data:
            self._put(self.canvas, self.cursor_x, self.cursor_y, char)
            self.cursor_x += 1
            if self.cursor_x >= self.canvas_width:
                self.cursor_x = 0
                self.cursor_y = min(self.cursor_y + 1, self.canvas_height - 1)
        self.dirty = True
        self.message = ""

    # --------------------------------------------------------------- rendering

    def _ensure_cursor_visible(self, width: int, height: int) -> None:
        if self.cursor_x < self.scroll_x:
            self.scroll_x = self.cursor_x
        elif self.cursor_x >= self.scroll_x + width:
            self.scroll_x = self.cursor_x - width + 1
        if self.cursor_y < self.scroll_y:
            self.scroll_y = self.cursor_y
        elif self.cursor_y >= self.scroll_y + height:
            self.scroll_y = self.cursor_y - height + 1
        self.scroll_x = min(max(self.scroll_x, 0),
                            max(self.canvas_width - width, 0))
        self.scroll_y = min(max(self.scroll_y, 0),
                            max(self.canvas_height - height, 0))

    def _sketch_fragments(self) -> StyleAndTextTuples:
        size = self.app.output.get_size()
        width = max(size.columns, 1)
        height = max(size.rows - 3, 1)
        self._ensure_cursor_visible(width, height)
        grid = self._preview_canvas()
        out: StyleAndTextTuples = []
        end_y = min(self.scroll_y + height, self.canvas_height)
        end_x = min(self.scroll_x + width, self.canvas_width)
        for y in range(self.scroll_y, end_y):
            text = "".join(grid[y][self.scroll_x:end_x])
            if (y == self.cursor_y
                    and self.scroll_x <= self.cursor_x < end_x):
                index = self.cursor_x - self.scroll_x
                if index:
                    out.append(("", text[:index]))
                out.append(("class:pad.cursor", text[index:index + 1]))
                if index + 1 < len(text):
                    out.append(("", text[index + 1:]))
            else:
                out.append(("", text))
            out.append(("", "\n"))
        return out

    # ------------------------------------------------------------- key bindings

    def _create_key_bindings(self) -> KeyBindings:
        kb = KeyBindings()
        sketch = Condition(lambda: self.view == "sketch" and not self.show_help)
        text_tool = Condition(
            lambda: self.view == "sketch" and self.tool == "text" and not self.show_help,
        )
        moving_tool = Condition(
            lambda: self.view == "sketch" and self.tool != "text" and not self.show_help,
        )
        shape_tool = Condition(
            lambda: (self.view == "sketch" and not self.show_help
                     and self.tool in ("line", "box", "arrow")),
        )
        escape_area = Condition(lambda: self.show_help or self.view == "sketch")

        # Registered before the global function-key bindings so F1/F2/F5/F10
        # keep working while the text tool is typing.
        @kb.add(Keys.Any, filter=text_tool)
        def _(event):
            self._text_key(event.key_sequence[-1].key, event.data)
            event.app.invalidate()

        for key, dx, dy in (
            (Keys.Left, -1, 0), (Keys.Right, 1, 0),
            (Keys.Up, 0, -1), (Keys.Down, 0, 1),
        ):
            @kb.add(key, filter=moving_tool)
            def _(event, dx=dx, dy=dy):
                self._move_cursor(dx, dy)
                event.app.invalidate()

        @kb.add("space", filter=shape_tool)
        @kb.add("enter", filter=shape_tool)
        def _(event):
            self._shape_space()
            event.app.invalidate()

        @kb.add("p", filter=moving_tool)
        def _(event):
            self._set_tool("pen")

        @kb.add("l", filter=moving_tool)
        def _(event):
            self._set_tool("line")

        @kb.add("r", filter=moving_tool)
        def _(event):
            self._set_tool("box")

        @kb.add("a", filter=moving_tool)
        def _(event):
            self._set_tool("arrow")

        @kb.add("t", filter=moving_tool)
        def _(event):
            self._set_tool("text")

        @kb.add("e", filter=moving_tool)
        def _(event):
            self._set_tool("erase")

        @kb.add("v", filter=moving_tool)
        def _(event):
            self._set_tool("select")

        @kb.add("u", filter=moving_tool)
        def _(event):
            self._undo()

        @kb.add("y", filter=moving_tool)
        def _(event):
            self._redo()

        @kb.add("[", filter=moving_tool)
        def _(event):
            self._cycle_brush(-1)

        @kb.add("]", filter=moving_tool)
        def _(event):
            self._cycle_brush(1)

        @kb.add("c-l", filter=sketch)
        def _(event):
            self._clear_sketch()

        @kb.add("escape", is_global=True, filter=escape_area)
        def _(event):
            self._cancel_mouse()
            if self.show_help:
                self.show_help = False
                self._focus_current()
            elif self.shape_start is not None:
                self.shape_start = None
                self.message = "shape cancelled"
            elif self.tool != "select":
                self._set_tool("select")
            else:
                self.save()
                event.app.exit()

        @kb.add("f1", is_global=True)
        def _(event):
            self._cancel_mouse()
            self.show_help = not self.show_help
            if self.show_help:
                self.help_area.buffer.cursor_position = 0
            self._focus_current()
            event.app.invalidate()

        @kb.add("f2", is_global=True)
        def _(event):
            self._switch_view("sketch" if self.view == "notes" else "notes")

        @kb.add("f5", is_global=True)
        @kb.add("c-s", is_global=True)
        def _(event):
            self.save()
            event.app.invalidate()

        @kb.add("f10", is_global=True)
        def _(event):
            self.save()
            event.app.exit()

        return kb
