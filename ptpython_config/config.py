"""ptpython configuration (tested with ptpython 3.0.32, prompt_toolkit 3.0.53, Python 3.13).

Linux and WSL location: ~/.config/ptpython/config.py

Debugging keys
--------------
F9 opens the last exception: chained exceptions, frames, source, locals.
F5 toggles the floating live runtime window: tabs for full stacks, heap
types, open sockets, tasks/coroutines and open files, refreshed while open.
F10 opens a persistent notepad and ASCII sketchpad; Notes are a multiline
editor, Sketch has mouse or keyboard pen/line/box/arrow/text tools, undo/redo
and pan-by-cursor.
Each command is compiled as "<repl-N>" so tracebacks show its source.

Trace viewer
------------
F8 cycles off -> record the next command -> record every command -> off.
F7 opens the last trace (Python 3.12+), with views: Summary, Tree, Steps,
Flow, Objects, Timeline, Profile, Source heat map, Memory, Flame
(samples), OS (audit/syscalls, key !) and C stacks (perf native stacks,
key @). H opens trace history; S opens settings; V chooses a view; ? opens
the scrollable guide. In Steps/Flow, P (or Space) starts a replay, Space
pauses/resumes, +/- changes speed, and P stops it; Flow shows only the
history up to the replay position. In Flow, M toggles a left-to-right
component architecture map with object state lines.
`tracing.audit = True` records OS-facing audit events;
`tracing.c_stacks = True` samples CPython/native C stacks with perf on
Linux/WSL; `lens.attach_strace(path)` and `lens.attach_cstacks(path)`
merge external native logs.
In the viewer, S sets what the next recording includes (C calls, lines,
bytecode, memory, library stubs, C stacks, mode), focus, watchpoints, tracepoints,
stop conditions and suppressions; x suppresses the function on the
selected row, and i focuses the selected library stub's module.
At the prompt, `tracing` shows and changes the same settings, and `lens`
is the session (history, record(), run(), run_script(), run_module(),
run_entrypoint()). F9 opens the exception chain and links to a trace when
one is attached. Use `ptlens shell -m module` (or a script/`--call`) to load
a whole module or program into this enhanced ptpython.
Files: trace_recorder.py, trace_session.py, trace_store.py,
trace_sampling.py, trace_live.py, trace_viewer.py and scratchpad.py next to
this config.

Editing modes
-------------
F4 cycles Emacs -> Vi -> Helix, and the F2 menu lists all three. The
status bar shows Helix (NOR), (SEL) or (INS).

ptpython only knows Vi and Emacs, so Helix is built on top of vi mode:
it turns vi mode on and adds its own bindings, which take priority while
Helix is the active mode. Choosing Vi turns them off and leaves plain vi.

Helix mode
----------
Insert mode is plain vi insert mode. Normal mode is select-then-act:
motions select text, then an action key operates on the selection.

Normal mode keys
  h j k l       move (collapse selection; extend in select mode)
  w b e         select to next word start / previous word start / word end
  W B E         same, WORD (whitespace-delimited)
  x             select line; repeat to extend down
  %             select whole buffer
  v             toggle select (extend) mode
  ;             collapse selection to cursor
  Alt-;         flip selection direction
  d / Alt-d     delete selection (yank / no yank)
  c / Alt-c     change selection (yank / no yank)
  y             yank selection
  p / P         paste after / before
  r<char>       replace every selected char with <char>
  i / a         insert at selection start / after selection end
  I / A         insert at line start (first non-blank) / line end
  o / O         open line below / above
  u / U         undo / redo
  gh gl gs      line start / line end / first non-blank
  gg ge         buffer start / buffer end
  Esc           collapse selection, leave select mode

Counts work for motions (3w). Anything not listed falls through to vi.
Yanks use ptpython's in-process clipboard, not the system clipboard.
"""

from __future__ import annotations

from prompt_toolkit.application import get_app, get_app_or_none
from prompt_toolkit.buffer import Buffer
from prompt_toolkit.clipboard import ClipboardData
from prompt_toolkit.document import Document
from prompt_toolkit.enums import EditingMode
from prompt_toolkit.filters import Condition
from prompt_toolkit.key_binding.key_processor import KeyPressEvent
from prompt_toolkit.key_binding.vi_state import InputMode
from prompt_toolkit.keys import Keys
from prompt_toolkit.selection import PasteMode, SelectionState, SelectionType
from ptpython.layout import CompletionVisualisation
from ptpython.python_input import CompletePrivateAttributes

__all__ = ["configure"]


class _HelixState:
    """Per-process state that prompt_toolkit's vi state has no slot for."""

    enabled = False  # True while Helix is the active editing mode
    extend = False  # True while in Helix select mode ("v")


_state = _HelixState()


@Condition
def _helix_normal() -> bool:
    """Vi navigation mode, with or without an active selection.

    prompt_toolkit's own vi_navigation_mode filter turns off as soon as a
    selection exists, which is the normal state in Helix, so we need our own.
    """
    app = get_app()
    vi = app.vi_state
    return (
        _state.enabled
        and app.editing_mode == EditingMode.VI
        and vi.input_mode == InputMode.NAVIGATION
        and vi.operator_func is None
        and not vi.waiting_for_digraph
        and not app.current_buffer.read_only()
    )


# ---------------------------------------------------------------- helpers


def _last_index(buf: Buffer) -> int:
    return max(len(buf.text) - 1, 0)


def _clamp(buf: Buffer, pos: int) -> int:
    return min(max(pos, 0), _last_index(buf))


def _select(buf: Buffer, anchor: int, head: int) -> None:
    """Select the inclusive range [anchor, head], cursor on head."""
    if not buf.text:
        buf.exit_selection()
        return
    anchor, head = _clamp(buf, anchor), _clamp(buf, head)
    buf.cursor_position = head
    buf.selection_state = SelectionState(anchor, SelectionType.CHARACTERS)


def _move_head(buf: Buffer, head: int) -> None:
    """Move the cursor; extend the selection in select mode, else collapse."""
    if _state.extend:
        if buf.selection_state is None:
            buf.start_selection(SelectionType.CHARACTERS)
        buf.cursor_position = _clamp(buf, head)
    else:
        buf.exit_selection()
        buf.cursor_position = _clamp(buf, head)


def _selection_bounds(buf: Buffer) -> tuple[int, int]:
    """Inclusive (start, end) of the selection, or the cursor char if none."""
    if buf.selection_state is None:
        return buf.cursor_position, buf.cursor_position
    anchor = buf.selection_state.original_cursor_position
    return min(anchor, buf.cursor_position), max(anchor, buf.cursor_position)


def _ensure_selection(buf: Buffer) -> None:
    """Helix always has at least a one-char selection; mirror that."""
    if buf.selection_state is None and buf.text:
        _select(buf, buf.cursor_position, buf.cursor_position)


def _word_motion(buf: Buffer, kind: str, big: bool, count: int) -> None:
    for _ in range(count):
        cur = buf.cursor_position
        # When repeating a motion, start past the previous head so that
        # "w w" selects the next word rather than re-selecting the same one.
        # This applies in both normal and select (extend) mode: in select
        # mode the previous selection is already there from `v`.
        repeating = buf.selection_state is not None
        if kind == "b":
            start = cur - 1 if repeating and cur > 0 else cur
            doc = Document(buf.text, start)
            head = start + (doc.find_previous_word_beginning(WORD=big) or -start)
        else:
            start = cur + 1 if repeating and cur < _last_index(buf) else cur
            doc = Document(buf.text, start)
            if kind == "w":
                rel = doc.find_next_word_beginning(WORD=big)
                head = (start + rel - 1) if rel else len(buf.text) - 1
            else:  # "e"
                rel = doc.find_next_word_ending(WORD=big)
                head = (start + rel - 1) if rel else len(buf.text) - 1

        if _state.extend:
            _move_head(buf, head)
        else:
            _select(buf, start, head)


def _store(event: KeyPressEvent, data: ClipboardData) -> None:
    event.app.clipboard.set_data(data)


def _take_selection(buf: Buffer, cut: bool) -> ClipboardData:
    _ensure_selection(buf)
    if buf.selection_state is None:  # empty buffer
        return ClipboardData("")
    return buf.cut_selection() if cut else buf.copy_selection()


def _enter_insert(event: KeyPressEvent) -> None:
    _state.extend = False
    event.current_buffer.exit_selection()
    event.app.vi_state.input_mode = InputMode.INSERT


# ---------------------------------------------------------- editing modes

EDITING_MODES = ("Emacs", "Vi", "Helix")


def current_editing_mode(repl) -> str:
    if not repl.vi_mode:
        return "Emacs"
    return "Helix" if _state.enabled else "Vi"


def set_editing_mode(repl, name: str) -> None:
    """Switch to "Emacs", "Vi" or "Helix"."""
    if name not in EDITING_MODES:
        raise ValueError(f"unknown editing mode {name!r}, expected {EDITING_MODES}")
    _state.enabled = name == "Helix"
    _state.extend = False
    repl.vi_mode = name != "Emacs"
    app = get_app_or_none()
    if app is None:  # Called from configure(), before the app exists.
        return
    app.current_buffer.exit_selection()
    if repl.vi_mode:
        app.vi_state.input_mode = InputMode.INSERT


def _cycle_editing_mode(repl) -> None:
    i = EDITING_MODES.index(current_editing_mode(repl))
    set_editing_mode(repl, EDITING_MODES[(i + 1) % len(EDITING_MODES)])


def _install_mode_switching(repl) -> None:
    """Make Helix a peer of Vi and Emacs in F4 and the F2 menu."""
    from ptpython.python_input import Option

    # F4: ptpython's own binding only flips vi_mode. Extra bindings are
    # merged last, so this one wins.
    @repl.add_key_binding("f4")
    def _(event):
        _cycle_editing_mode(repl)

    # F2 menu: replace the two-value "Editing mode" option.
    for category in repl.options:
        for i, option in enumerate(category.options):
            if option.title == "Editing mode":
                category.options[i] = Option(
                    title="Editing mode",
                    description="Emacs, Vi or Helix key bindings.",
                    get_current_value=lambda: current_editing_mode(repl),
                    get_values=lambda: {
                        name: (lambda name=name: set_editing_mode(repl, name))
                        for name in EDITING_MODES
                    },
                )


def _helix_status_fragments(python_input):
    """Status-bar mode label for Helix: Helix (NOR), (SEL), (INS) or (REP)."""
    from prompt_toolkit.mouse_events import MouseEvent, MouseEventType

    def on_click(mouse_event: MouseEvent):
        if mouse_event.event_type != MouseEventType.MOUSE_DOWN:
            return NotImplemented
        _cycle_editing_mode(python_input)
        return None

    app = get_app()
    if app.vi_state.input_mode in (InputMode.INSERT, InputMode.INSERT_MULTIPLE):
        label = "INS"
    elif app.vi_state.input_mode == InputMode.REPLACE:
        label = "REP"
    elif _state.extend:
        label = "SEL"
    else:
        label = "NOR"

    style = "class:status-toolbar.input-mode"
    result = []
    if python_input.title:
        from prompt_toolkit.formatted_text import to_formatted_text

        result.extend(to_formatted_text(python_input.title))
    result.append((style, "[F4] ", on_click))
    result.append((style, f"Helix ({label})", on_click))
    result.append(("class:status-toolbar", "    "))
    return result


def _install_status_bar() -> None:
    """Show the Helix mode and the TRACE marker in ptpython's status bar.

    ptpython looks up get_inputmode_fragments as a module global on every
    redraw, so replacing it is enough. Vi and Emacs still render through
    ptpython's own function. Re-running the config replaces this wrapper
    instead of stacking a second one.
    """
    import ptpython.layout as pt_layout

    current = pt_layout.get_inputmode_fragments
    original = getattr(current, "_config_original", current)

    def get_inputmode_fragments(python_input):
        if _state.enabled and python_input.vi_mode:
            result = _helix_status_fragments(python_input)
        else:
            result = list(original(python_input))
        session = _trace_state.session
        if session is not None and session.armed:
            levels = session.settings.levels()[1:] if session.settings else ()
            extra = "".join(f" +{name.split()[0]}" for name in levels)
            label = {"sample": "SAMPLE", "both": "TRACE+SAMPLE"}.get(
                session.settings.mode, "TRACE")
            if session.mode == "next":
                label += "-NEXT"
            result.append(("class:status-toolbar.input-mode", f" {label}{extra} "))
        live = getattr(python_input, "_lens_live", None)
        if live is not None:
            if live.visible:
                result.append(("class:status-toolbar.input-mode", " LIVE "))
            else:
                result.append(("class:status-toolbar", " [F5] Live "))
        if getattr(python_input, "_lens_pad", None) is not None:
            result.append(("class:status-toolbar", " [F10] Pad "))
        return result

    get_inputmode_fragments._config_original = original
    pt_layout.get_inputmode_fragments = get_inputmode_fragments


# --------------------------------------------------------------- bindings


def _install_helix(repl) -> None:
    def bind(*keys: str | Keys):
        return repl.add_key_binding(*keys, filter=_helix_normal)

    @bind(Keys.Escape)
    def _(event: KeyPressEvent) -> None:
        _state.extend = False
        event.current_buffer.exit_selection()

    # ---- cursor motions
    @bind("h")
    def _(event):
        buf = event.current_buffer
        _move_head(buf, buf.cursor_position - event.arg)

    @bind("l")
    def _(event):
        buf = event.current_buffer
        _move_head(buf, buf.cursor_position + event.arg)

    @bind("j")
    def _(event):
        buf = event.current_buffer
        target = buf.cursor_position + buf.document.get_cursor_down_position(
            count=event.arg
        )
        _move_head(buf, target)

    @bind("k")
    def _(event):
        buf = event.current_buffer
        target = buf.cursor_position + buf.document.get_cursor_up_position(
            count=event.arg
        )
        _move_head(buf, target)

    for key, kind, big in (
        ("w", "w", False), ("b", "b", False), ("e", "e", False),
        ("W", "w", True), ("B", "b", True), ("E", "e", True),
    ):
        def make(kind=kind, big=big):
            def handler(event):
                _word_motion(event.current_buffer, kind, big, event.arg)
            return handler

        bind(key)(make())

    # ---- goto (g prefix)
    @bind("g", "h")
    def _(event):
        doc = event.current_buffer.document
        _move_head(event.current_buffer, doc.cursor_position + doc.get_start_of_line_position())

    @bind("g", "l")
    def _(event):
        doc = event.current_buffer.document
        end = doc.cursor_position + doc.get_end_of_line_position()
        _move_head(event.current_buffer, end - 1 if doc.current_line else end)

    @bind("g", "s")
    def _(event):
        doc = event.current_buffer.document
        _move_head(
            event.current_buffer,
            doc.cursor_position
            + doc.get_start_of_line_position(after_whitespace=True),
        )

    @bind("g", "g")
    def _(event):
        _move_head(event.current_buffer, 0)

    @bind("g", "e")
    def _(event):
        _move_head(event.current_buffer, len(event.current_buffer.text))

    # ---- selection manipulation
    @bind("x")
    def _(event):
        buf = event.current_buffer
        state = buf.selection_state
        if state is not None and state.type == SelectionType.LINES:
            buf.cursor_position += buf.document.get_cursor_down_position(
                count=event.arg
            )
        else:
            buf.exit_selection()
            buf.start_selection(SelectionType.LINES)
            if event.arg > 1:
                buf.cursor_position += buf.document.get_cursor_down_position(
                    count=event.arg - 1
                )

    @bind("%")
    def _(event):
        buf = event.current_buffer
        _select(buf, 0, len(buf.text) - 1)

    @bind("v")
    def _(event):
        buf = event.current_buffer
        _state.extend = not _state.extend
        if _state.extend:
            _ensure_selection(buf)

    @bind(";")
    def _(event):
        event.current_buffer.exit_selection()

    @bind(Keys.Escape, ";")
    def _(event):
        buf = event.current_buffer
        if buf.selection_state is not None:
            anchor = buf.selection_state.original_cursor_position
            buf.selection_state.original_cursor_position = buf.cursor_position
            buf.cursor_position = anchor

    # ---- actions
    @bind("d")
    def _(event):
        _state.extend = False
        _store(event, _take_selection(event.current_buffer, cut=True))

    @bind(Keys.Escape, "d")
    def _(event):
        _state.extend = False
        _take_selection(event.current_buffer, cut=True)

    @bind("c")
    def _(event):
        _store(event, _take_selection(event.current_buffer, cut=True))
        _enter_insert(event)

    @bind(Keys.Escape, "c")
    def _(event):
        _take_selection(event.current_buffer, cut=True)
        _enter_insert(event)

    @bind("y")
    def _(event):
        buf = event.current_buffer
        state = buf.selection_state
        pos = buf.cursor_position
        _store(event, _take_selection(buf, cut=False))
        # Helix keeps the selection after a yank; copy_selection clears it.
        buf.cursor_position = pos
        buf.selection_state = state

    @bind("p")
    def _(event):
        buf = event.current_buffer
        _, end = _selection_bounds(buf)
        buf.exit_selection()
        buf.cursor_position = end
        buf.paste_clipboard_data(
            event.app.clipboard.get_data(), paste_mode=PasteMode.VI_AFTER
        )

    @bind("P")
    def _(event):
        buf = event.current_buffer
        start, _ = _selection_bounds(buf)
        buf.exit_selection()
        buf.cursor_position = start
        buf.paste_clipboard_data(
            event.app.clipboard.get_data(), paste_mode=PasteMode.VI_BEFORE
        )

    @bind("r", Keys.Any)
    def _(event):
        buf = event.current_buffer
        if not buf.text:
            return
        start, end = _selection_bounds(buf)
        if buf.selection_state is not None and (
            buf.selection_state.type == SelectionType.LINES
        ):
            start = buf.text.rfind("\n", 0, start) + 1
            nl = buf.text.find("\n", end)
            end = (nl if nl >= 0 else len(buf.text)) - 1
        char = event.data
        segment = buf.text[start : end + 1]
        # Keep newlines so replacing a multi-line selection keeps its shape.
        replaced = "".join(ch if ch == "\n" else char for ch in segment)
        pos = buf.cursor_position
        buf.text = buf.text[:start] + replaced + buf.text[end + 1 :]
        buf.cursor_position = pos
        buf.exit_selection()

    # ---- entering insert mode
    @bind("i")
    def _(event):
        buf = event.current_buffer
        start, _ = _selection_bounds(buf)
        buf.cursor_position = start
        _enter_insert(event)

    @bind("a")
    def _(event):
        buf = event.current_buffer
        _, end = _selection_bounds(buf)
        buf.cursor_position = min(end + 1, len(buf.text))
        _enter_insert(event)

    @bind("I")
    def _(event):
        buf = event.current_buffer
        buf.exit_selection()
        buf.cursor_position += buf.document.get_start_of_line_position(
            after_whitespace=True
        )
        _enter_insert(event)

    @bind("A")
    def _(event):
        buf = event.current_buffer
        buf.exit_selection()
        buf.cursor_position += buf.document.get_end_of_line_position()
        _enter_insert(event)

    @bind("o")
    def _(event):
        buf = event.current_buffer
        buf.exit_selection()
        buf.insert_line_below(copy_margin=True)
        _enter_insert(event)

    @bind("O")
    def _(event):
        buf = event.current_buffer
        buf.exit_selection()
        buf.insert_line_above(copy_margin=True)
        _enter_insert(event)

    # ---- history
    @bind("u")
    def _(event):
        event.current_buffer.exit_selection()
        event.current_buffer.undo()

    @bind("U")
    def _(event):
        event.current_buffer.exit_selection()
        event.current_buffer.redo()



# ------------------------------------------------------------ trace viewer
#
# F8 turns recording on or off; while on, each command you run is traced.
# F7 opens the last trace (Tab switches between call tree and replay).
# The last trace is also available in the REPL as `_trace`.
# Implementation: trace_recorder.py and trace_viewer.py next to this file.


def _config_dir() -> str:
    # ptpython exec()s this file without __file__; the code object knows it.
    import os

    return os.path.dirname(os.path.realpath(_config_dir.__code__.co_filename))


def _load_sibling(name: str):
    """Import <config dir>/<name>.py under a private module name."""
    import importlib.util
    import os
    import sys

    module_name = f"_ptpython_config_{name}"
    if module_name in sys.modules:
        return sys.modules[module_name]
    path = os.path.join(_config_dir(), f"{name}.py")
    spec = importlib.util.spec_from_file_location(module_name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


class _TraceState:
    session = None  # trace_session.TraceSession, owning recorder + history
    settings = None  # trace_recorder.TraceSettings, shared with the viewer
    viewer = None
    exceptions = None


_trace_state = _TraceState()


def _trace_for_exception(session, exc):
    """The most recent trace recorded while `exc` escaped, if any."""
    if session is None:
        return None
    for trace in reversed(session.history):
        if session.exception_for(trace) is exc:
            return trace
    return None


async def _debug_loop(session, viewer, exceptions, trace, exception, start="trace"):
    """Run the trace and exception viewers, following their cross-links.

    TraceViewer may return ("history", another_trace) when the user picks a
    trace from the history view, or "exception" to open F9.  ExceptionViewer
    may return "trace" to jump back.  Both run in the caller's terminal.
    """
    jump = False
    jump_name = None
    jump_line = None
    while True:
        if start == "exception":
            if exception is None:
                return
            ev = exceptions.ExceptionViewer(exception, trace=trace)
            result = await ev.run_async() if hasattr(ev, "run_async") else await ev.app.run_async()
            if isinstance(result, tuple) and result and result[0] == "trace":
                jump_name, jump_line = result[1], result[2]
                jump = False
            elif result == "trace":
                jump = True
                jump_name = jump_line = None
            else:
                return
            if trace is None or session is None:
                return
            start = "trace"
            continue
        if trace is None:
            return
        if session is not None:
            try:
                slot = session.history.index(trace)
            except ValueError:
                slot = None
            exception = session.exception_for(trace)
        else:
            slot = None
        v = viewer.TraceViewer(
            trace, settings=_trace_state.settings, exception=exception,
            history=session.history if session is not None else None,
            history_index=slot, jump_to_exception=jump,
            jump_name=jump_name, jump_line=jump_line,
        )
        jump = False
        jump_name = jump_line = None
        result = await v.run_async()
        if isinstance(result, tuple) and result[0] == "history" and session is not None:
            trace = session.select(result[1])
            continue
        if result == "exception" and exception is not None:
            start = "exception"
            continue
        return


def _install_tracing(
    repl,
    c_calls: bool = False,
    lines: bool = False,
    bytecode: bool = False,
    suppress: tuple[str, ...] = (),
    max_events: int = 50_000,
    include_libraries: bool = False,
    mode: str = "events",
    memory: bool = False,
    focus: tuple[str, ...] = (),
    watchpoints: tuple[str, ...] = (),
    tracepoints: tuple[str, ...] = (),
    stop_conditions: tuple[str, ...] = (),
    history: int = 50,
    history_dir: str | None = None,
    library_stubs: bool = False,
    audit: bool = False,
    audit_patterns=None,
    c_stacks: bool = False,
    perf_hz: int = 99,
) -> None:
    """F8 records, F7 views. The keyword arguments are the starting settings;
    change them at the prompt (`tracing`) or in the viewer (S)."""
    import os
    import sys

    from prompt_toolkit.application import in_terminal, run_in_terminal

    def notify(message: str) -> None:
        run_in_terminal(lambda: print(message))

    if sys.version_info < (3, 12):

        @repl.add_key_binding("f8")
        @repl.add_key_binding("f7")
        def _(event):
            notify("Tracing needs Python 3.12+ (uses sys.monitoring).")

        return

    recorder = _load_sibling("trace_recorder")
    viewer = _load_sibling("trace_viewer")
    session_module = _load_sibling("trace_session")
    store_module = _load_sibling("trace_store")
    if _trace_state.session is not None:
        _trace_state.session.close()
    settings = recorder.TraceSettings(
        c_calls, lines, bytecode, suppress, max_events,
        focus=focus, watchpoints=watchpoints, tracepoints=tuple(
            p if isinstance(p, recorder.TracePoint) else recorder.TracePoint(p)
            for p in tracepoints),
        stop_conditions=stop_conditions, mode=mode, memory=memory,
        include_libraries=include_libraries, library_stubs=library_stubs,
        audit=audit, audit_patterns=audit_patterns,
        c_stacks=c_stacks, perf_hz=perf_hz,
    )
    if history_dir is None:
        history_dir = os.environ.get("PTPYTHON_LENS_HISTORY_DIR")
        if history_dir is None:
            history_dir = store_module.default_history_dir()
        elif history_dir.strip().lower() in ("", "0", "off", "none"):
            history_dir = None  # in-memory history only
    session = session_module.TraceSession(
        settings, history=history, history_dir=history_dir,
        exclude_files=(os.path.join(_config_dir(), "config.py"),),
    )
    _trace_state.session = session
    _trace_state.settings = settings
    _trace_state.viewer = viewer
    _trace_state.exceptions = _load_sibling("exception_viewer")

    def expose_settings() -> None:
        # `tracing` and `lens` at the prompt.  Replacing (not setdefault) also
        # fixes the references after the config is reloaded.
        namespace = repl.get_globals()
        if namespace.get("tracing") is not settings:
            namespace["tracing"] = settings
        if namespace.get("lens") is not session:
            namespace["lens"] = session

    def should_trace(line: str) -> bool:
        return (
            session.armed
            and line.strip() != ""
            and not line.lstrip().startswith("!")
        )

    def finish(exception: BaseException | None) -> None:
        trace = session.stop(exception)
        repl.get_globals()["_trace"] = trace
        notes = []
        if trace.truncated:
            notes.append("truncated")
        if trace.stop_reason:
            notes.append(f"stopped: {trace.stop_reason}")
        if trace.sampling is not None and not trace.events:
            counted = f"{trace.sampling.count} samples"
        else:
            calls = len(trace.nodes)
            counted = f"{calls} call{'s' if calls != 1 else ''}"
        note = f" ({', '.join(notes)})" if notes else ""
        print(
            f"[trace] {counted} in {viewer.duration(trace.duration_ns)}{note}. "
            "Press F7 to explore."
        )

    def eval(line: str):
        expose_settings()
        if not should_trace(line):
            return original_eval(line)
        session.start(line, from_arm=True)
        error: BaseException | None = None
        try:
            return original_eval(line)
        except BaseException as exc:
            error = exc
            raise
        finally:
            finish(error)

    async def eval_async(line: str):
        expose_settings()
        if not should_trace(line):
            return await original_eval_async(line)
        session.start(line, from_arm=True)
        error: BaseException | None = None
        try:
            return await original_eval_async(line)
        except BaseException as exc:
            error = exc
            raise
        finally:
            finish(error)

    # Only PythonRepl has eval(); a bare PythonInput (ptpython used as an
    # input widget) gets the keys but nothing to trace. Always wrap the
    # original methods, so re-running the config doesn't stack wrappers.
    if hasattr(repl, "eval"):
        if not hasattr(repl, "_untraced_eval"):
            repl._untraced_eval = repl.eval
            repl._untraced_eval_async = repl.eval_async
        original_eval = repl._untraced_eval
        original_eval_async = repl._untraced_eval_async
        repl.eval = eval
        repl.eval_async = eval_async
        # Make `tracing` and `lens` available before the first prompt command.
        # Shell launchers (and startup code) can then record a whole program
        # whose module namespace is the same dictionary the prompt uses.
        expose_settings()

    @repl.add_key_binding("f8")
    def _(event):
        mode = session.cycle_arm()
        if mode == "next":
            message = "Tracing the next command — run it, then press F7."
        elif mode == "on":
            message = "Tracing every command — F8 again to turn it off; F7 opens the last trace."
        else:
            message = "Tracing off."
        # Headless tests and bare PythonInput have no running application;
        # their F8 binding is deliberately silent.
        try:
            if getattr(event, "app", None) is not None:
                notify(message)
        except Exception:
            pass

    @repl.add_key_binding("f7")
    def _(event):
        if session.last is None:
            notify("No trace yet. Press F8, run a command, then F7.")
            return
        trace = session.last

        async def show() -> None:
            async with in_terminal():
                try:
                    await _debug_loop(
                        session, viewer, _trace_state.exceptions,
                        trace, session.exception_for(trace),
                    )
                except Exception as e:  # A viewer bug must not break the REPL.
                    print(f"Trace viewer failed: {type(e).__name__}: {e}")

        event.app.create_background_task(show())



# ------------------------------------------------- REPL source and F9 explorer
#
# ptpython compiles every command as "<stdin>", so source for functions you
# defined earlier is lost: tracebacks show no code lines. Each command is
# compiled as "<repl-N>" instead and registered with linecache, so
# tracebacks, pdb, the exception explorer and the trace viewer show source.
#
# F9 opens the last exception: chain, frames, source and locals per frame.


class _SourceState:
    counter = 0
    last_text: str | None = None


_sources = _SourceState()


def _is_repl_filename(filename: str) -> bool:
    return filename == "<stdin>" or filename.startswith("<repl-")


def _install_repl_sources(repl) -> None:
    import linecache
    import sys

    if not hasattr(repl, "_compile_with_flags"):
        return  # A bare PythonInput: nothing is compiled.

    def compile_with_flags(code: str, mode: str):
        # ptpython compiles each command twice (as an expression, then as
        # statements); both must get the same name.
        if code != _sources.last_text:
            _sources.counter += 1
            _sources.last_text = code
        filename = f"<repl-{_sources.counter}>"
        # mtime None tells linecache.checkcache() to keep the entry.
        linecache.cache[filename] = (
            len(code),
            None,
            code.splitlines(keepends=True),
            filename,
        )
        return compile(
            code, filename, mode, flags=repl.get_compiler_flags(), dont_inherit=True
        )

    repl._compile_with_flags = compile_with_flags

    # ptpython hides its own frames by cutting the traceback at the first
    # "<stdin>" frame. Do the same for "<repl-N>" before it prints, which
    # also keeps pdb.pm() and the F9 explorer free of REPL internals.
    if not hasattr(repl, "_original_handle_exception"):
        repl._original_handle_exception = repl._handle_exception
    original = repl._original_handle_exception

    def handle_exception(e: BaseException) -> None:
        tb = e.__traceback__
        while tb is not None and not _is_repl_filename(tb.tb_frame.f_code.co_filename):
            tb = tb.tb_next
        if tb is not None:
            e.__traceback__ = tb
        original(e)
        sys.last_exc = e  # pdb.pm() on 3.12+ reads this one.

    repl._handle_exception = handle_exception


def _install_exception_explorer(repl) -> None:
    import sys

    from prompt_toolkit.application import in_terminal, run_in_terminal

    @repl.add_key_binding("f9")
    def _(event):
        exc = getattr(sys, "last_exc", None) or getattr(sys, "last_value", None)
        if exc is None:
            run_in_terminal(lambda: print("No exception yet."))
            return
        session = _trace_state.session
        trace = _trace_for_exception(session, exc)
        # F9 does not need tracing, so it also works on Python 3.10/3.11 where
        # _install_tracing returned early and did not populate these.
        viewer = _trace_state.viewer or _load_sibling("trace_viewer")
        exceptions = _trace_state.exceptions or _load_sibling("exception_viewer")

        async def show() -> None:
            async with in_terminal():
                try:
                    await _debug_loop(
                        session, viewer, exceptions,
                        trace, exc, start="exception",
                    )
                except Exception as e:  # A viewer bug must not break the REPL.
                    print(f"Exception explorer failed: {type(e).__name__}: {e}")

        event.app.create_background_task(show())


def _install_live_inspector(repl) -> None:
    """Add the F5 floating live runtime window to the prompt layout."""
    # The pane is for the interactive REPL; a bare PythonInput has no eval loop
    # and no place to put the persistent window.
    if not hasattr(repl, "eval") or getattr(repl, "_lens_live", None) is not None:
        return
    live_module = _load_sibling("trace_live")
    live = live_module.LiveInspector(repl)
    if not live.install():
        return
    repl._lens_live = live

    @repl.add_key_binding("f5")
    def _(event):
        live.toggle()


def _install_scratchpad(repl) -> None:
    """Expose the F10 notepad/sketchpad full-screen tool."""
    if not hasattr(repl, "eval") or getattr(repl, "_lens_pad", None) is not None:
        return
    from prompt_toolkit.application import in_terminal

    pad_module = _load_sibling("scratchpad")
    repl._lens_pad = pad_module

    @repl.add_key_binding("f10")
    def _(event):
        async def show() -> None:
            async with in_terminal():
                try:
                    pad = pad_module.Scratchpad(
                        input=event.app.input, output=event.app.output,
                    )
                    await pad.run_async()
                except Exception as e:  # A pad bug must not break the REPL.
                    print(f"Pad failed: {type(e).__name__}: {e}")

        event.app.create_background_task(show())


def configure(repl):
    # Completion
    repl.complete_while_typing = True
    repl.completion_visualisation = CompletionVisualisation.POP_UP
    repl.completion_menu_scroll_offset = 1
    repl.enable_fuzzy_completion = True
    # Hide _private and __dunder__ names until there is nothing public to show.
    repl.complete_private_attributes = CompletePrivateAttributes.IF_NO_PUBLIC
    # Left off on purpose: it evaluates the expression under the cursor while
    # you type, which can run properties or __getitem__ with side effects.
    repl.enable_dictionary_completion = False

    # History
    # Grey inline suggestion from history; Right arrow or Ctrl-E accepts it.
    repl.enable_auto_suggest = True
    # Prefix search on Up arrow conflicts with complete_while_typing.
    # Use Ctrl-R to search history instead.
    repl.enable_history_search = False

    # Inline help
    repl.show_signature = True
    repl.show_docstring = False  # Too tall to keep open; enable in the F2 menu.

    # Editing
    _install_helix(repl)
    _install_mode_switching(repl)
    # F8 record, F7 view. Starting settings; change them later with S in the
    # viewer or `tracing` at the prompt. Suppress patterns: "Kernel.handle",
    # "*.event", "tinyloop.py:42".
    _install_tracing(repl, c_calls=False, lines=False, bytecode=False, suppress=())
    _install_repl_sources(repl)
    _install_exception_explorer(repl)  # F9
    _install_live_inspector(repl)  # F5
    _install_scratchpad(repl)  # F10
    _install_status_bar()
    set_editing_mode(repl, "Helix")  # "Emacs", "Vi" or "Helix"; F4 cycles.
    repl.cursor_shape_config = "Modal (vi)"  # Bar in insert, block in normal.
    repl.enable_input_validation = True
    repl.highlight_matching_parenthesis = True
    repl.enable_open_in_editor = True  # Ctrl-X Ctrl-E opens $VISUAL/$EDITOR.
    repl.enable_system_bindings = True  # Meta-! runs a shell command.
    repl.paste_mode = False  # F6 toggles.
    # Off so the terminal's own scrolling and text selection keep working.
    # The pad and the trace viewer turn mouse support on only while they run.
    repl.enable_mouse_support = False
    repl.confirm_exit = False

    # Layout and output
    repl.show_line_numbers = True
    repl.show_status_bar = True
    repl.show_sidebar_help = True
    repl.show_meta_enter_message = True
    repl.wrap_lines = True
    repl.insert_blank_line_after_output = False
    repl.enable_pager = True  # Page output taller than the screen.

    # Colors
    # "default-ansi" follows the terminal palette, so a base16 terminal theme
    # applies here too.
    repl.enable_syntax_highlighting = True
    repl.use_code_colorscheme("one-dark")
