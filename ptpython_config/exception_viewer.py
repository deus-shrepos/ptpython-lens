"""Full-screen explorer for the last exception raised at the REPL.

Left: the exception, one line on where it was raised and how it is chained,
the exception chain as a table (causes, contexts, ExceptionGroup members;
n/p to switch) and the traceback as a table (j/k to move). Right: source
around the selected frame's line and its locals with their types.

Works on Python 3.10+ and needs no recording: a traceback keeps every frame
and its variables alive. When the exception has an attached trace (recorded
by F8), t opens F7 at the selected frame's step; the trace viewer's Ctrl-E
returns here. Source lines are syntax highlighted when Pygments is present.
"""

from __future__ import annotations

import importlib.util
import linecache
import os
import reprlib
import sys
import sysconfig
from dataclasses import dataclass
from types import FrameType, TracebackType

from prompt_toolkit.application import Application
from prompt_toolkit.formatted_text import StyleAndTextTuples
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.key_binding.key_processor import KeyPressEvent
from prompt_toolkit.keys import Keys
from prompt_toolkit.layout import HSplit, Layout, VSplit, Window
from prompt_toolkit.layout.controls import FormattedTextControl
from prompt_toolkit.layout.dimension import Dimension
from prompt_toolkit.styles import Style

__all__ = ["ExceptionViewer"]


def _load_helper(name: str):
    module_name = f"_ptpython_config_{name}"
    module = sys.modules.get(module_name)
    if module is None:
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), f"{name}.py")
        spec = importlib.util.spec_from_file_location(module_name, path)
        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        spec.loader.exec_module(module)
    return module


SOURCE = _load_helper("trace_source")


def real_loc(filename: str, line: int | None = None) -> str:
    """'<repl-3>:1' or 'module.py:12': the name Python itself reports."""
    base = filename if filename.startswith("<") else filename.rsplit("/", 1)[-1]
    return f"{base}:{line}" if line else base


def fit(text: str, width: int) -> str:
    """Pad or cut `text` to exactly `width` columns."""
    if width <= 0:
        return ""
    if len(text) > width:
        return text[: max(width - 1, 0)] + "\u2026"
    return text.ljust(width)

STYLE = Style.from_dict(
    {
        "header": "reverse",
        "footer": "#888888",
        "sep": "#444444",
        "sel": "reverse",
        "dim": "#888888",
        "guide": "#555555",
        "title": "bold",
        "name": "bold",
        "value": "#5fafd7",
        "error": "#ff5f5f",
        "error.strong": "#ff5f5f bold",
        "current": "#ffd75f bold",
        "lib": "#888888",
        "colhead": "#888888 underline",
        "syn.keyword": "#ff79c6",
        "syn.builtin": "#8be9fd",
        "syn.def": "#50fa7b",
        "syn.string": "#f1fa8c",
        "syn.number": "#bd93f9",
        "syn.comment": "#6272a4",
        "syn.operator": "#ffb86b",
        "syn.decorator": "#ffb86b",
        "syn.class": "#8be9fd",
        "syn.self": "#f8f8f2 italic",
        "syn.const": "#bd93f9",
    }
)

SOURCE_CONTEXT = 5  # lines shown above and below the failing line


def _make_repr() -> reprlib.Repr:
    r = reprlib.Repr()
    r.maxstring = 120
    r.maxother = 120
    r.maxlist = r.maxtuple = r.maxset = r.maxfrozenset = r.maxdeque = 10
    r.maxdict = 10
    r.maxlevel = 3
    return r


_repr = _make_repr()


def safe_repr(value: object) -> str:
    try:
        return _repr.repr(value)
    except Exception as e:
        return f"<repr failed: {type(e).__name__}>"


def format_exception(exc: BaseException) -> str:
    try:
        message = str(exc)
    except Exception:
        message = "<str failed>"
    name = type(exc).__name__
    return f"{name}: {message}" if message else name


def _library_roots() -> tuple[str, ...]:
    roots = set()
    for key in ("stdlib", "platstdlib", "purelib", "platlib"):
        path = sysconfig.get_paths().get(key)
        if path:
            roots.add(os.path.realpath(path))
    return tuple(roots)


_LIB_ROOTS = _library_roots()


def is_library_file(filename: str) -> bool:
    if filename.startswith("<"):
        return filename.startswith("<frozen")
    path = os.path.realpath(filename)
    return any(path.startswith(root + os.sep) for root in _LIB_ROOTS)


@dataclass(slots=True)
class FrameInfo:
    frame: FrameType
    lineno: int
    name: str  # readable name
    filename: str
    library: bool


@dataclass(slots=True)
class ExceptionInfo:
    exc: BaseException
    relation: str  # how it leads to the next one: "cause", "context", "member", "final"
    frames: list[FrameInfo]


def _frames_of(tb: TracebackType | None) -> list[FrameInfo]:
    frames = []
    while tb is not None:
        code = tb.tb_frame.f_code
        frames.append(
            FrameInfo(
                frame=tb.tb_frame,
                lineno=tb.tb_lineno,
                name=getattr(code, "co_qualname", code.co_name),
                filename=code.co_filename,
                library=is_library_file(code.co_filename),
            )
        )
        tb = tb.tb_next
    return frames


def collect_exceptions(exc: BaseException) -> list[ExceptionInfo]:
    """The exception plus its causes, contexts and group members.

    Ordered like Python prints them: the earliest cause first, the exception
    that reached the REPL last.
    """
    out: list[ExceptionInfo] = []
    seen: set[int] = set()

    def visit(e: BaseException, relation: str) -> None:
        if id(e) in seen or len(out) >= 50:
            return
        seen.add(id(e))
        if e.__cause__ is not None:
            visit(e.__cause__, "cause")
        elif e.__context__ is not None and not e.__suppress_context__:
            visit(e.__context__, "context")
        out.append(ExceptionInfo(e, relation, _frames_of(e.__traceback__)))
        for sub in getattr(e, "exceptions", ()) or ():
            if isinstance(sub, BaseException):
                visit(sub, "member")

    visit(exc, "final")
    return out


class ExceptionViewer:
    def __init__(self, exc: BaseException, input=None, output=None, trace=None) -> None:
        self.chain = collect_exceptions(exc)
        self.final = exc
        self.trace = trace
        self.exc_index = next(
            (i for i, info in enumerate(self.chain) if info.exc is exc),
            len(self.chain) - 1,
        )
        self.frame_index = self._default_frame()
        self._source_cache: dict[str, tuple[list[str], list[list[tuple[str, str]]]]] = {}
        self.app: Application[None] = Application(
            layout=self._create_layout(),
            key_bindings=self._create_key_bindings(),
            style=STYLE,
            full_screen=True,
            mouse_support=True,
            input=input,
            output=output,
        )

    def _source_lines(self, filename: str, globals):
        cached = self._source_cache.get(filename)
        if cached is None:
            lines = linecache.getlines(filename, globals) or linecache.getlines(filename)
            text = "".join(lines)
            cached = (text.splitlines(), SOURCE.lex_lines(text))
            self._source_cache[filename] = cached
        return cached

    async def run_async(self, **kwargs):
        return await self.app.run_async(**kwargs)

    @property
    def current(self) -> ExceptionInfo:
        return self.chain[self.exc_index]

    def _default_frame(self) -> int:
        """The innermost frame of your own code: usually where to look first."""
        frames = self.current.frames
        for i in range(len(frames) - 1, -1, -1):
            if not frames[i].library:
                return i
        return max(len(frames) - 1, 0)

    # ------------------------------------------------------------- layout

    def _rows(self) -> int:
        return self.app.output.get_size().rows

    def _create_layout(self) -> Layout:
        header = Window(FormattedTextControl(self._header), height=1, style="class:header")
        footer = Window(FormattedTextControl(self._footer), height=1, style="class:footer")
        left = Window(
            FormattedTextControl(self._story_pane),
            wrap_lines=False,
            width=lambda: Dimension.exact(
                max(int(self.app.output.get_size().columns * 0.45), 24)
            ),
        )
        right = Window(FormattedTextControl(self._frame_pane), wrap_lines=False)
        sep = Window(width=1, char="│", style="class:sep")
        return Layout(HSplit([header, VSplit([left, sep, right]), footer]))

    def _header(self) -> StyleAndTextTuples:
        n = len(self.chain)
        where = f"   exception {self.exc_index + 1} of {n}" if n > 1 else ""
        trace = "   TRACE available (t)" if self.trace is not None else ""
        return [("bold", f" {format_exception(self.final)[:90]}"), ("", where + trace)]

    def _footer(self) -> StyleAndTextTuples:
        keys = " j/k frame  g/G outermost/innermost"
        if len(self.chain) > 1:
            keys += "  n/p exception"
        if self.trace is not None:
            keys += "  t open trace"
        return [("", keys + "  q quit")]

    def _relation(self, index: int) -> str:
        info = self.chain[index]
        nxt = index + 2  # 1-based number of the next exception
        return {
            "cause": f"cause of {nxt}",
            "context": f"handled when {nxt} was raised",
            "member": "in an ExceptionGroup",
        }.get(info.relation, "reached the prompt" if info.exc is self.final else "")

    def _story_pane(self) -> StyleAndTextTuples:
        info = self.current
        width = max(int(self.app.output.get_size().columns * 0.45), 24)
        out: StyleAndTextTuples = [("class:error.strong", f" {format_exception(info.exc)}\n")]

        # One line of context: where it was raised and how it is chained.
        origin = info.frames[-1] if info.frames else None
        parts: StyleAndTextTuples = []
        if origin is not None:
            parts += [("class:dim", " raised in "), ("class:name", origin.name),
                      ("class:dim", f" at {real_loc(origin.filename, origin.lineno)}")]
        if self.exc_index > 0:
            before = self.chain[self.exc_index - 1]
            how = {"cause": "from", "context": "while handling"}.get(before.relation)
            if how:
                parts += [("class:dim", f", {how} "), ("class:error", type(before.exc).__name__)]
        if info.exc is self.final:
            parts.append(("class:dim", "; not caught"))
        out += parts + [("", "\n")]
        for note in getattr(info.exc, "__notes__", ()) or ():
            out.append(("class:dim", f" note: {note}\n"))

        # Exception chain table.
        if len(self.chain) > 1:
            out.append(("", "\n"))
            out.append(("class:title", " Exceptions"))
            out.append(("class:dim", "  n/p to switch\n"))
            exc_w = max(width - 28, 16)
            out.append(("class:colhead", f"    {'#':>2}  {fit('exception', exc_w)}  relation".ljust(width)))
            out.append(("", "\n"))
            for i, item in enumerate(self.chain):
                sel = i == self.exc_index
                line: StyleAndTextTuples = [
                    ("class:dim", f"  {'*' if sel else ' '} {i + 1:>2}  "),
                    ("class:error", fit(format_exception(item.exc), exc_w) + "  "),
                    ("class:dim", self._relation(i)),
                ]
                if sel:
                    line = [(f"{st} class:sel", tx) for st, tx in line]
                out += line + [("", "\n")]

        # Traceback table.
        out.append(("", "\n"))
        out.append(("class:title", " Traceback"))
        out.append(("class:dim", "  outermost first, j/k to move\n"))
        if not info.frames:
            out.append(("class:dim", "    (no traceback)\n"))
            return out
        name_w = min(max([len("function")] + [len(f.name) for f in info.frames]), max(width - 24, 12))
        out.append(("class:colhead", f"    {'#':>2}  {fit('function', name_w)}  location".ljust(width)))
        out.append(("", "\n"))
        used = sum(text.count("\n") for _, text in out)
        available = max(self._rows() - 2 - used, 3)
        start = max(0, min(self.frame_index - available // 2, len(info.frames) - available))
        for i in range(start, min(start + available, len(info.frames))):
            f = info.frames[i]
            line = [
                ("class:dim", f"    {i + 1:>2}  "),
                ("class:lib" if f.library else "class:name", fit(f.name, name_w) + "  "),
                ("class:dim", real_loc(f.filename, f.lineno)),
            ]
            if i == len(info.frames) - 1:
                line.append(("class:error", "  raised here"))
            if i == self.frame_index:
                line = [(f"{st} class:sel", tx) for st, tx in line]
            out += line + [("", "\n")]
        return out

    def _frame_pane(self) -> StyleAndTextTuples:
        info = self.current
        if not info.frames:
            return []
        f = info.frames[self.frame_index]
        width = max(self.app.output.get_size().columns - int(self.app.output.get_size().columns * 0.45) - 2, 20)
        out: StyleAndTextTuples = [
            ("class:title", f" {f.name}"),
            ("class:dim", f"  {real_loc(f.filename, f.lineno)}\n\n"),
            ("class:title", " Source\n"),
        ]
        lines, lexed = self._source_lines(f.filename, f.frame.f_globals)
        if lines:
            lo = max(f.lineno - SOURCE_CONTEXT, 1)
            hi = min(f.lineno + SOURCE_CONTEXT, len(lines))
            num_w = len(str(hi))
            for n in range(lo, hi + 1):
                here = n == f.lineno
                out.append(("class:current" if here else "class:dim",
                            f"  {n:>{num_w}} {'>' if here else ' '} "))
                tokens = lexed[n - 1] if n - 1 < len(lexed) else []
                if not tokens:
                    tokens = [("", lines[n - 1])]
                for style, text in tokens:
                    if here:
                        style = (style + " class:current") if style else "class:current"
                    out.append((style, text))
                out.append(("", "\n"))
        else:
            out.append(("class:dim", "  not available (exec'd or generated code)\n"))

        out.append(("", "\n"))
        out.append(("class:title", " Locals\n"))
        if f.frame.f_code.co_name == "<module>":
            out.append(("class:dim", "  module globals, not listed\n"))
            return out
        local_vars = [(k, v) for k, v in f.frame.f_locals.items() if not k.startswith(".")]
        if not local_vars:
            out.append(("class:dim", "  none\n"))
            return out
        name_w = min(max([len("name")] + [len(k) for k, _ in local_vars]), 16)
        type_w = min(max([len("type")] + [len(type(v).__name__) for _, v in local_vars]), 14)
        out.append(("class:colhead", f"  {fit('name', name_w)}  {fit('type', type_w)}  value".ljust(width - 1)))
        out.append(("", "\n"))
        room = max(self._rows() - 2 - (2 * SOURCE_CONTEXT + 1) - 8, 3)
        value_w = max(width - name_w - type_w - 7, 10)
        for i, (name, value) in enumerate(local_vars):
            if i >= room:
                out.append(("class:dim", f"  ... {len(local_vars) - room} more\n"))
                break
            out.append(("class:name", f"  {fit(name, name_w)}  "))
            out.append(("class:dim", f"{fit(type(value).__name__, type_w)}  "))
            out.append(("class:value", fit(safe_repr(value), value_w).rstrip() + "\n"))
        return out

    # ----------------------------------------------------------- bindings

    def _create_key_bindings(self) -> KeyBindings:
        kb = KeyBindings()

        @kb.add("q")
        @kb.add("escape", eager=True)
        @kb.add("c-c")
        def _(event: KeyPressEvent) -> None:
            event.app.exit()

        def move(delta: int) -> None:
            n = len(self.current.frames)
            if n:
                self.frame_index = min(max(self.frame_index + delta, 0), n - 1)

        @kb.add("j")
        @kb.add("down")
        @kb.add(Keys.ScrollDown)
        def _(event):
            move(event.arg)

        @kb.add("k")
        @kb.add("up")
        @kb.add(Keys.ScrollUp)
        def _(event):
            move(-event.arg)

        @kb.add("t")
        def _(event):
            if self.trace is None:
                return
            frames = self.current.frames
            if frames and 0 <= self.frame_index < len(frames):
                frame = frames[self.frame_index]
                event.app.exit(result=("trace", frame.name, frame.lineno))
            else:
                event.app.exit(result="trace")

        @kb.add("g")
        def _(event):
            self.frame_index = 0

        @kb.add("G")
        def _(event):
            self.frame_index = max(len(self.current.frames) - 1, 0)

        def switch(delta: int) -> None:
            self.exc_index = (self.exc_index + delta) % len(self.chain)
            self.frame_index = self._default_frame()

        @kb.add("n")
        def _(event):
            switch(+1)

        @kb.add("p")
        def _(event):
            switch(-1)

        return kb
