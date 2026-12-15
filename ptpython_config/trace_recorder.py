"""Execution trace recorder for ptpython.

Records what one REPL command does: every call, return, exception, and every
suspend/resume of coroutines and generators, with the call stack, the top
frame's locals, and a snapshot of asyncio tasks whenever a task hands control
back to the event loop.

Built on sys.monitoring (Python 3.12+), which reports yields, resumes, returns
and unwinds as distinct events and costs nothing for code it has been told to
ignore. Only code outside the standard library and site-packages is recorded
by default, so the trace shows your code rather than asyncio internals.

Limitations
  - Records the thread that ran the command; other threads are ignored.
  - Values are shown with reprlib, so large or exotic objects are truncated.
    repr() runs your __repr__ methods; tracing is suspended while it does.
  - Stops recording after max_events and marks the trace as truncated.
  - Costs roughly 5-10 microseconds per recorded event, so tight loops in
    your own code run hundreds of times slower while traced. Library code is
    switched off after its first event and runs at close to full speed.
"""

from __future__ import annotations

import dis
import fnmatch
import inspect
import linecache
import os
import re
import reprlib
import sys
import sysconfig
import threading
import time
from dataclasses import dataclass, field
from types import CodeType, FrameType, FunctionType, MethodType

__all__ = ["TraceSettings", "Change", "Event", "Node", "Participant", "TaskState", "Trace", "Tracer", "SUPPORTED", "is_repl_filename", "safe_repr"]

SUPPORTED = sys.version_info >= (3, 12)

_CO_COROUTINE = 0x0080
_CO_GENERATOR = 0x0020
_CO_ASYNC_GENERATOR = 0x0200
_CO_VARARGS = 0x0004
_CO_VARKEYWORDS = 0x0008

_CONTROL_FLOW_EXCEPTIONS = (StopIteration, StopAsyncIteration, GeneratorExit)

# Pseudo-filenames of code typed at the REPL. The ptpython config compiles
# each command as "<repl-N>"; plain ptpython uses "<stdin>".
REPL_FILENAME_PREFIX = "<repl-"


def is_repl_filename(filename: str) -> bool:
    return filename == "<stdin>" or filename.startswith(REPL_FILENAME_PREFIX)


# ----------------------------------------------------------------- settings


_LOCATION = re.compile(r"(.+):(\d+)")


class TraceSettings:
    """What to record. One instance is shared by the REPL, the recorder and
    the viewer, so a suppression added in the viewer applies to the next
    recording.

    c_calls   record calls into C code (builtins, methods of C types such as
              deque.append or coroutine.send) with their duration
    lines     record each line (statement) executed in traced code
    bytecode  record each bytecode instruction executed (very detailed)
    suppress  patterns; a matching call and everything it calls is not
              recorded. "TinyLoop.event" or "*.event" match a function's
              qualified name; "tinyloop.py:42" or "<repl-3>:5" match calls
              made from, and lines at, that location.
    """

    def __init__(self, c_calls: bool = False, lines: bool = False,
                 bytecode: bool = False, suppress=(), max_events: int = 50_000) -> None:
        self.c_calls = c_calls
        self.lines = lines
        self.bytecode = bytecode
        self.suppress: list[str] = list(suppress)
        self.max_events = max_events

    def add(self, pattern: str) -> None:
        pattern = pattern.strip()
        if pattern and pattern not in self.suppress:
            self.suppress.append(pattern)

    def remove(self, pattern: str) -> None:
        if pattern in self.suppress:
            self.suppress.remove(pattern)

    def levels(self) -> tuple[str, ...]:
        return ("calls",) + tuple(
            name for name, on in (("C calls", self.c_calls), ("lines", self.lines),
                                  ("bytecode", self.bytecode)) if on
        )

    def function_rule(self, qualname: str) -> str | None:
        for p in self.suppress:
            if not _LOCATION.fullmatch(p) and fnmatch.fnmatchcase(qualname, p):
                return p
        return None

    def location_rule(self, filename: str, line: int | None) -> str | None:
        if not line:
            return None
        base = filename if filename.startswith("<") else os.path.basename(filename)
        for p in self.suppress:
            m = _LOCATION.fullmatch(p)
            if m and int(m.group(2)) == line and (
                fnmatch.fnmatchcase(base, m.group(1)) or fnmatch.fnmatchcase(filename, m.group(1))
            ):
                return p
        return None

    def __repr__(self) -> str:
        on = ", ".join(self.levels())
        sup = ", ".join(self.suppress) or "nothing"
        return (f"tracing: records {on}; suppresses {sup}\n"
                "  set: tracing.c_calls / tracing.lines / tracing.bytecode = True\n"
                "  tracing.add('Kernel.handle'), tracing.remove(...), or S in the F7 viewer")


# --------------------------------------------------------------- data model


@dataclass(slots=True)
class Node:
    """One activation of a function (one frame), across all its resumes."""

    id: int
    parent: int | None
    name: str
    filename: str
    firstlineno: int
    kind: str  # "function", "coroutine", "generator", "async generator", "module"
    args: str
    start_ns: int
    first_event: int
    children: list[int] = field(default_factory=list)
    end_ns: int | None = None
    result: str | None = None
    exception: str | None = None
    task: str | None = None
    suspensions: int = 0
    owner: int = -1  # Participant this call belongs to (its self, coroutine or function)
    code: CodeType | None = None  # for showing bytecode

    @property
    def is_async(self) -> bool:
        return self.kind in ("coroutine", "async generator")

    @property
    def duration_ns(self) -> int | None:
        return None if self.end_ns is None else self.end_ns - self.start_ns


@dataclass(slots=True)
class Participant:
    """Something that sends or receives messages in the Flow view.

    kind "object": an instance (seen as `self`, or as a local variable of a
    user-defined class); its attributes are tracked. "class": the `cls` of a
    classmethod. "coroutine"/"generator"/"async generator": one activation.
    "function": all calls of one plain function. "command": the typed command.
    """

    id: int
    kind: str
    label: str
    type_name: str
    first_event: int
    initial: dict[str, str] = field(default_factory=dict)  # attributes when first seen
    # Where the object was seen held: ("Kernel.run", "task") = local `task` of
    # Kernel.run. In the order first seen, at most 8.
    held_as: list[tuple[str, str]] = field(default_factory=list)


@dataclass(slots=True, frozen=True)
class Change:
    """An attribute of a tracked object changed (noticed at `event`)."""

    event: int
    participant: int
    attr: str
    old: str | None  # None: the attribute was added
    new: str | None  # None: the attribute was deleted
    during: int  # node that was running when the change was noticed
    line: int = 0  # the statement that made it (exact when lines are recorded)


@dataclass(slots=True, frozen=True)
class TaskState:
    """One asyncio task at the moment a snapshot was taken."""

    name: str
    state: str  # "running", "waiting", "not started", "done", "cancelled"
    coroutines: tuple[str, ...]  # qualnames, outermost first (user code only)
    waiting_on: str  # repr of the innermost awaited object, "" if none


@dataclass(slots=True)
class Event:
    kind: str  # "call", "return", "yield", "resume", "raise", "unwind"
    node: int
    t_ns: int
    # call: the arguments; return/yield: repr of the value; raise/unwind:
    # "Type: message"; resume: "".
    value: str
    stack: tuple[int, ...]  # node ids, outermost first; last is `node`
    lines: tuple[int, ...]  # current line of each frame in `stack`
    locals: tuple[tuple[str, str], ...]
    task: str | None = None  # asyncio task this event ran in, if any
    tasks: tuple[TaskState, ...] | None = None  # asyncio snapshot, if taken here
    origin: int | None = None  # raise: the callee node the exception came from
    changed: tuple[int, ...] = ()  # participants whose attributes changed here
    # True when untraced code (a library, asyncio's loop) sits between this
    # frame and the traced caller in `stack`, e.g. a task stepped by asyncio.
    via: bool = False
    dur_ns: int | None = None  # ccall: time spent in the C function
    offset: int = -1  # op: bytecode offset of the instruction


@dataclass(slots=True)
class Trace:
    source: str
    nodes: list[Node]
    events: list[Event]
    roots: list[int]
    start_ns: int
    end_ns: int
    truncated: bool
    internal_errors: int
    participants: list[Participant] = field(default_factory=list)
    changes: list[Change] = field(default_factory=list)
    levels: tuple[str, ...] = ("calls",)
    suppressed: dict[str, int] = field(default_factory=dict)  # pattern -> calls skipped

    @property
    def duration_ns(self) -> int:
        return self.end_ns - self.start_ns


# ------------------------------------------------------------- formatting


# id(obj) -> label for objects the running trace tracks ("Task#2"). Values
# that contain them then read "deque([Task#2])" instead of an address.
_LABELS: dict[int, str] = {}
_ADDRESS = re.compile(r" at 0x[0-9a-fA-F]+")


class _LabelRepr(reprlib.Repr):
    def repr_instance(self, obj: object, level: int) -> str:
        label = _LABELS.get(id(obj))
        if label is not None:
            return label
        kind = type(obj).__name__
        if kind in ("coroutine", "generator", "async_generator"):
            code = getattr(obj, "cr_code", None) or getattr(obj, "gi_code", None) or getattr(obj, "ag_code", None)
            name = getattr(code, "co_qualname", "?") if code is not None else "?"
            return f"<{kind} {name}>"
        return _ADDRESS.sub("", super().repr_instance(obj, level))


def _make_repr() -> reprlib.Repr:
    r = _LabelRepr()
    r.maxstring = 60
    r.maxother = 60
    r.maxlist = r.maxtuple = r.maxset = r.maxfrozenset = r.maxdeque = 6
    r.maxdict = 6
    r.maxlevel = 3
    return r


_repr = _make_repr()


def safe_repr(value: object) -> str:
    try:
        label = _LABELS.get(id(value))
        if label is not None:
            return label
        return _ADDRESS.sub("", _repr.repr(value))
    except Exception as e:  # A user __repr__ that raises must not break us.
        return f"<repr failed: {type(e).__name__}>"


def format_exception(exc: BaseException) -> str:
    try:
        message = str(exc)
    except Exception:
        message = "<str failed>"
    if len(message) > 80:
        message = message[:77] + "..."
    name = type(exc).__name__
    return f"{name}: {message}" if message else name


_MISSING = getattr(getattr(sys, "monitoring", None), "MISSING", object())


def _c_call_text(func: object, arg0: object) -> str:
    """'deque.append  on deque([Task#1])', 'len(...)', 'heappush([...], ...)'."""
    name = getattr(func, "__qualname__", None) or getattr(func, "__name__", None) or type(func).__name__
    if isinstance(func, type):
        name = f"{name}()"
        return name if arg0 is _MISSING else f"{func.__name__}({safe_repr(arg0)}, ...)"
    receiver = getattr(func, "__objclass__", None)  # an unbound C method: arg0 is self
    if receiver is not None and arg0 is not _MISSING:
        return f"{name}  on {safe_repr(arg0)}"
    if arg0 is _MISSING:
        return f"{name}()"
    return f"{name}({safe_repr(arg0)}, ...)"


def _kind_of(code: CodeType) -> str:
    flags = code.co_flags
    if flags & _CO_ASYNC_GENERATOR:
        return "async generator"
    if flags & _CO_COROUTINE:
        return "coroutine"
    if flags & _CO_GENERATOR:
        return "generator"
    if code.co_name == "<module>":
        return "module"
    return "function"


def _format_args(code: CodeType, frame: FrameType) -> str:
    n = code.co_argcount + code.co_kwonlyargcount
    if code.co_flags & _CO_VARARGS:
        n += 1
    if code.co_flags & _CO_VARKEYWORDS:
        n += 1
    local_vars = frame.f_locals
    parts = []
    for name in code.co_varnames[:n]:
        # ".0" is the hidden iterator argument of comprehensions/genexprs;
        # self/cls are shown as the call's receiver instead.
        if name in local_vars and not name.startswith(".") and not (
            name in ("self", "cls") and name == code.co_varnames[0]
        ):
            parts.append(f"{name}={safe_repr(local_vars[name])}")
    return ", ".join(parts)


# ----------------------------------------------------------------- filter


def _library_roots() -> tuple[str, ...]:
    roots = set()
    for key in ("stdlib", "platstdlib", "purelib", "platlib"):
        path = sysconfig.get_paths().get(key)
        if path:
            roots.add(os.path.realpath(path))
    for path in sys.path:
        if path.endswith(("site-packages", "dist-packages")):
            roots.add(os.path.realpath(path))
    return tuple(sorted(roots))


class _CodeFilter:
    """Decides, once per code object, whether it is user code."""

    def __init__(self, include_libraries: bool, exclude_files: frozenset[str]) -> None:
        self.include_libraries = include_libraries
        self._roots = _library_roots()
        self._excluded = exclude_files | {os.path.realpath(__file__)}
        self._cache: dict[CodeType, bool] = {}

    def __call__(self, code: CodeType) -> bool:
        try:
            return self._cache[code]
        except KeyError:
            pass
        wanted = self._decide(code.co_filename)
        self._cache[code] = wanted
        return wanted

    def _decide(self, filename: str) -> bool:
        if filename.startswith("<"):
            # REPL input is wanted. Other pseudo-files ("<string>",
            # "<frozen ...>") are mostly generated code such as namedtuple
            # and dataclass methods, or the import system.
            return is_repl_filename(filename)
        path = os.path.realpath(filename)
        if path in self._excluded:
            return False
        if self.include_libraries:
            return True
        return not any(
            path == root or path.startswith(root + os.sep) for root in self._roots
        )


# ----------------------------------------------------------------- tracer


class Tracer:
    """Records one trace at a time. Not reentrant; use start()/stop()."""

    def __init__(
        self,
        max_events: int = 20_000,
        max_locals: int = 12,
        max_objects: int = 64,
        max_attrs: int = 24,
        include_libraries: bool = False,
        exclude_files: tuple[str, ...] = (),
        settings: TraceSettings | None = None,
    ) -> None:
        self.settings = settings or TraceSettings(max_events=max_events)
        self.max_events = max_events
        self.max_locals = max_locals
        self.max_objects = max_objects
        self.max_attrs = max_attrs
        self.include_libraries = include_libraries
        # Files never recorded, e.g. the ptpython config that wraps eval().
        self.exclude_files = frozenset(os.path.realpath(f) for f in exclude_files)
        self.last: Trace | None = None
        self._tool_id: int | None = None
        self._started = False  # between start() and stop()
        self._active = False  # accepting events; False after hitting the cap

    # -- public API

    def start(self, source: str) -> None:
        if not SUPPORTED:
            raise RuntimeError("tracing needs Python 3.12 or newer")
        if self._started:
            raise RuntimeError("a trace is already being recorded")

        self._source = source
        self._thread = threading.get_ident()
        self._wanted = _CodeFilter(self.include_libraries, self.exclude_files)
        self._nodes: list[Node] = []
        self._events: list[Event] = []
        self._roots: list[int] = []
        self._frame_node: dict[FrameType, int] = {}
        # Participants and object tracking.
        self._participants: list[Participant] = []
        self._changes: list[Change] = []
        self._obj_part: dict[int, int] = {}  # id(obj) -> participant
        self._obj_refs: dict[int, object] = {}  # keeps tracked objects alive, so ids stay unique
        self._obj_attrs: dict[int, dict[str, str]] = {}  # participant -> last snapshot
        self._func_part: dict[tuple[str, int, str], int] = {}
        self._label_counts: dict[str, int] = {}
        self._user_types: dict[type, bool] = {}
        self._busy = False
        self._truncated = False
        self._errors = 0
        # Settings are copied so changes during a recording apply to the next.
        st = self.settings
        self._rules = TraceSettings(st.c_calls, st.lines, st.bytecode, st.suppress, st.max_events)
        self.max_events = st.max_events
        self._has_rules = bool(self._rules.suppress)
        self._func_rules: dict[CodeType, str | None] = {}
        self._supp_frames: set[FrameType] = set()
        self._supp_counts: dict[str, int] = {}
        self._c_stack: list[tuple[FrameType, int, int]] = []  # (frame, offset, event)
        self._ops: dict[CodeType, dict[int, str]] = {}
        self._last_line: dict[FrameType, int] = {}  # frame -> last line executed
        self._start_ns = time.perf_counter_ns()

        mon = sys.monitoring
        self._tool_id = self._claim_tool_id()
        E = mon.events
        callbacks = {
            E.PY_START: self._on_start,
            E.PY_RESUME: self._on_resume,
            E.PY_RETURN: self._on_return,
            E.PY_YIELD: self._on_yield,
            E.PY_UNWIND: self._on_unwind,
            E.RAISE: self._on_raise,
        }
        if self._rules.c_calls:
            callbacks[E.CALL] = self._on_call
            callbacks[E.C_RETURN] = self._on_c_return
            callbacks[E.C_RAISE] = self._on_c_raise
        if self._rules.lines:
            callbacks[E.LINE] = self._on_line
        if self._rules.bytecode:
            callbacks[E.INSTRUCTION] = self._on_instruction
        self._registered = list(callbacks)
        for event, cb in callbacks.items():
            mon.register_callback(self._tool_id, event, cb)
        # Earlier traces may have DISABLEd locations; re-enable them so this
        # trace sees code whose filter decision could differ (e.g. after
        # toggling include_libraries).
        mon.restart_events()
        self._started = self._active = True
        mon.set_events(self._tool_id, sum(callbacks))

    def stop(self) -> Trace:
        if not self._started:
            raise RuntimeError("no trace is being recorded")
        self._release()
        end = time.perf_counter_ns()
        trace = Trace(
            source=self._source,
            nodes=self._nodes,
            events=self._events,
            roots=self._roots,
            start_ns=self._start_ns,
            end_ns=end,
            truncated=self._truncated,
            internal_errors=self._errors,
            participants=self._participants,
            changes=self._changes,
            levels=self._rules.levels(),
            suppressed=dict(self._supp_counts),
        )
        self._supp_frames = set()
        self._c_stack = []
        self._last_line = {}
        self._frame_node = {}  # Drop frame references (and their locals).
        self._obj_refs = {}  # and references to tracked objects
        _LABELS.clear()
        self.last = trace
        return trace

    # -- tool id management

    @staticmethod
    def _claim_tool_id() -> int:
        mon = sys.monitoring
        for tool_id in (mon.PROFILER_ID, 3, 4):
            if mon.get_tool(tool_id) is None:
                mon.use_tool_id(tool_id, "ptpython-trace")
                return tool_id
        raise RuntimeError("no free sys.monitoring tool id (another profiler?)")

    def _release(self) -> None:
        self._started = self._active = False
        if self._tool_id is None:
            return
        mon = sys.monitoring
        mon.set_events(self._tool_id, 0)
        for event in getattr(self, "_registered", ()):
            mon.register_callback(self._tool_id, event, None)
        mon.free_tool_id(self._tool_id)
        self._tool_id = None

    # -- callbacks
    #
    # Each callback runs inside the traced program. It must never raise and
    # must ignore events caused by its own repr() calls, hence _guard().

    def _guard(self, code: CodeType) -> object:
        """Return DISABLE, IGNORE (None) or the instrumented frame."""
        if not self._active or self._busy:
            return None
        if threading.get_ident() != self._thread:
            return None  # Not DISABLE: that would also hide it on our thread.
        if not self._wanted(code):
            return sys.monitoring.DISABLE
        # 0 is _guard, 1 is the callback, 2 is the instrumented frame.
        return sys._getframe(2)

    def _on_start(self, code: CodeType, offset: int) -> object:
        frame = self._guard(code)
        if not isinstance(frame, FrameType):
            return frame
        self._record(frame, code, "call", None)
        return None

    def _on_resume(self, code: CodeType, offset: int) -> object:
        frame = self._guard(code)
        if not isinstance(frame, FrameType):
            return frame
        self._record(frame, code, "resume", None)
        return None

    def _on_return(self, code: CodeType, offset: int, value: object) -> object:
        frame = self._guard(code)
        if not isinstance(frame, FrameType):
            return frame
        self._record(frame, code, "return", value)
        return None

    def _on_yield(self, code: CodeType, offset: int, value: object) -> object:
        frame = self._guard(code)
        if not isinstance(frame, FrameType):
            return frame
        self._record(frame, code, "yield", value)
        return None

    # PY_UNWIND and RAISE cannot be disabled, so these never return DISABLE.

    def _on_unwind(self, code: CodeType, offset: int, exc: BaseException) -> None:
        frame = self._guard(code)
        if isinstance(frame, FrameType):
            self._record(frame, code, "unwind", exc)

    def _on_raise(self, code: CodeType, offset: int, exc: BaseException) -> None:
        if isinstance(exc, _CONTROL_FLOW_EXCEPTIONS):
            return  # Raised internally by every await/for loop that finishes.
        frame = self._guard(code)
        if isinstance(frame, FrameType):
            self._record(frame, code, "raise", exc)

    def _on_call(self, code: CodeType, offset: int, func: object, arg0: object) -> object:
        frame = self._guard(code)
        if not isinstance(frame, FrameType):
            return frame
        if self._is_python_callable(func):
            return None  # PY_START will report it
        self._record(frame, code, "ccall", (func, arg0, offset))
        return None

    # C_RETURN and C_RAISE come with CALL and cannot be disabled.

    def _on_c_return(self, code: CodeType, offset: int, func: object, arg0: object) -> None:
        self._end_c_call(offset, raised=False)

    def _on_c_raise(self, code: CodeType, offset: int, func: object, arg0: object) -> None:
        self._end_c_call(offset, raised=True)

    def _end_c_call(self, offset: int, raised: bool) -> None:
        if not self._c_stack or self._busy:
            return
        frame, at, index = self._c_stack[-1]
        if at != offset or sys._getframe(2) is not frame:
            return
        self._c_stack.pop()
        e = self._events[index]
        e.dur_ns = time.perf_counter_ns() - e.t_ns
        if raised:
            e.value += "  (raised)"

    def _on_line(self, code: CodeType, line: int) -> object:
        frame = self._guard(code)
        if not isinstance(frame, FrameType):
            return frame
        self._record(frame, code, "line", line)
        return None

    def _on_instruction(self, code: CodeType, offset: int) -> object:
        frame = self._guard(code)
        if not isinstance(frame, FrameType):
            return frame
        self._record(frame, code, "op", offset)
        return None

    def _is_python_callable(self, func: object) -> bool:
        target = func.__func__ if isinstance(func, MethodType) else func
        if isinstance(target, FunctionType):
            return True
        if isinstance(func, type):
            # A class whose __init__ is Python code: PY_START reports it.
            init = getattr(func, "__init__", None)
            return isinstance(init, FunctionType)
        return False

    # -- suppression

    def _suppressed(self, frame: FrameType, code: CodeType, kind: str) -> bool:
        """True if this event belongs to a suppressed call or statement."""
        if frame in self._supp_frames:
            if kind in ("return", "unwind"):
                self._supp_frames.discard(frame)
            return True
        if kind == "call" and frame not in self._frame_node:
            rule = self._func_rules.get(code, "")
            if rule == "":
                rule = self._func_rules[code] = self._rules.function_rule(
                    getattr(code, "co_qualname", code.co_name))
            caller = frame.f_back
            if rule is None and caller is not None and caller in self._frame_node:
                rule = self._rules.location_rule(caller.f_code.co_filename, caller.f_lineno)
            if rule is not None:
                self._supp_frames.add(frame)
                self._supp_counts[rule] = self._supp_counts.get(rule, 0) + 1
                return True
        elif kind in ("line", "op", "ccall"):
            if self._rules.location_rule(code.co_filename, frame.f_lineno) is not None:
                return True
        # Inside a suppressed call: a suppressed frame sits between this
        # frame and its nearest recorded ancestor.
        f = frame.f_back
        while f is not None:
            if f in self._supp_frames:
                return True
            if f in self._frame_node:
                return False
            f = f.f_back
        return False

    # -- recording

    def _record(self, frame: FrameType, code: CodeType, kind: str, value) -> None:
        self._busy = True
        try:
            if len(self._events) >= self.max_events:
                self._truncated = True
                self._active = False
                sys.monitoring.set_events(self._tool_id, 0)
                return
            if self._has_rules and self._suppressed(frame, code, kind):
                return
            if kind in ("ccall", "line", "op"):
                self._record_detail(frame, code, kind, value)
            else:
                self._record_inner(frame, code, kind, value)
        except Exception:
            self._errors += 1
        finally:
            self._busy = False

    def _record_inner(self, frame: FrameType, code: CodeType, kind: str, value) -> None:
        now = time.perf_counter_ns()
        node_id = self._frame_node.get(frame)

        if node_id is None:
            # First time we see this frame. Normally a "call", but a frame can
            # also first appear mid-flight (e.g. a generator created before
            # tracing started), so create a node for any event.
            node_id = self._new_node(frame, code, now)
        node = self._nodes[node_id]

        text = ""
        tasks = None
        origin = None
        if kind == "call":
            text = node.args
        elif kind == "return":
            node.result = text = safe_repr(value)
            node.end_ns = now
        elif kind == "yield":
            node.suspensions += 1
            text = safe_repr(value)
            if node.is_async:
                tasks = self._tasks_snapshot_if_outermost(frame, value)
        elif kind == "raise":
            text = format_exception(value)
            # RAISE also fires in each caller an exception propagates into.
            last = self._events[-1] if self._events else None
            if (
                last is not None
                and last.kind == "unwind"
                and self._nodes[last.node].parent == node_id
            ):
                origin = last.node
        elif kind == "unwind":
            node.exception = text = format_exception(value)
            node.end_ns = now

        changed = self._scan_objects(frame, node_id)
        stack, lines = self._stack_of(frame)
        event = Event(
            kind=kind,
            node=node_id,
            t_ns=now,
            value=text,
            stack=stack,
            lines=lines,
            locals=self._locals_of(frame),
            task=self._current_task_name(),
            tasks=tasks,
            origin=origin,
            changed=changed,
            via=frame.f_back is not None and frame.f_back not in self._frame_node,
        )
        self._events.append(event)

        if kind in ("return", "unwind"):
            self._frame_node.pop(frame, None)

    def _record_detail(self, frame: FrameType, code: CodeType, kind: str, value) -> None:
        """C calls, lines and bytecode instructions (opt-in levels)."""
        now = time.perf_counter_ns()
        node_id = self._frame_node.get(frame)
        if node_id is None:
            node_id = self._new_node(frame, code, now)
        stack, lines = self._stack_of(frame)
        offset = -1
        local_vars: tuple[tuple[str, str], ...] = ()
        changed: tuple[int, ...] = ()
        if kind == "ccall":
            func, arg0, offset = value
            text = _c_call_text(func, arg0)
        elif kind == "line":
            text = linecache.getline(code.co_filename, value, frame.f_globals).strip()
            local_vars = self._locals_of(frame)
            changed = self._scan_objects(frame, node_id)  # per-statement attribution
            self._last_line[frame] = value
        else:  # op
            offset = value
            ops = self._ops.get(code)
            if ops is None:
                ops = self._ops[code] = {
                    ins.offset: f"{ins.opname} {ins.argrepr}".strip()
                    for ins in dis.get_instructions(code)
                }
            text = ops.get(offset, "?")
        event = Event(
            kind=kind, node=node_id, t_ns=now, value=text, stack=stack, lines=lines,
            locals=local_vars, task=self._current_task_name(), changed=changed,
            via=frame.f_back is not None and frame.f_back not in self._frame_node,
            offset=offset,
        )
        self._events.append(event)
        if kind == "ccall":
            self._c_stack.append((frame, offset, len(self._events) - 1))

    def _new_node(self, frame: FrameType, code: CodeType, now: int) -> int:
        parent = self._nearest_recorded_ancestor(frame)
        node_id = len(self._nodes)
        node = Node(
            id=node_id,
            parent=parent,
            name=getattr(code, "co_qualname", code.co_name),
            filename=code.co_filename,
            firstlineno=code.co_firstlineno,
            kind=_kind_of(code),
            args=_format_args(code, frame),
            start_ns=now,
            first_event=len(self._events),
            task=self._current_task_name() if code.co_flags & _CO_COROUTINE else None,
            code=code,
        )
        self._nodes.append(node)
        self._frame_node[frame] = node_id
        node.owner = self._owner_of(frame, code, node)
        if parent is None:
            self._roots.append(node_id)
        else:
            self._nodes[parent].children.append(node_id)
        return node_id

    def _nearest_recorded_ancestor(self, frame: FrameType) -> int | None:
        f = frame.f_back
        while f is not None:
            node_id = self._frame_node.get(f)
            if node_id is not None:
                return node_id
            f = f.f_back
        return None

    def _stack_of(self, frame: FrameType) -> tuple[tuple[int, ...], tuple[int, ...]]:
        """Recorded frames from outermost to `frame`, with current lines.

        While a coroutine runs, its awaiter is its f_back, so this is also the
        await chain.
        """
        ids: list[int] = []
        lines: list[int] = []
        f: FrameType | None = frame
        while f is not None:
            node_id = self._frame_node.get(f)
            if node_id is not None:
                ids.append(node_id)
                lines.append(f.f_lineno or 0)
            f = f.f_back
        ids.reverse()
        lines.reverse()
        return tuple(ids), tuple(lines)

    def _locals_of(self, frame: FrameType) -> tuple[tuple[str, str], ...]:
        if frame.f_code.co_name == "<module>":
            return ()  # REPL globals: noisy and large.
        out = []
        for name, value in frame.f_locals.items():
            if name.startswith("."):
                continue  # Hidden comprehension iterator.
            if len(out) >= self.max_locals:
                out.append(("...", "more locals not shown"))
                break
            out.append((name, safe_repr(value)))
        return tuple(out)

    # -- participants and object state

    def _new_participant(self, kind: str, base: str, type_name: str, numbered: bool) -> Participant:
        if numbered:
            n = self._label_counts.get(base, 0) + 1
            self._label_counts[base] = n
            label = f"{base}#{n}"
        else:
            label = base
        p = Participant(len(self._participants), kind, label, type_name, len(self._events))
        self._participants.append(p)
        return p

    def _owner_of(self, frame: FrameType, code: CodeType, node: Node) -> int:
        if code.co_name == "<module>":
            key = ("<command>", 0, "")
            pid = self._func_part.get(key)
            if pid is None:
                pid = self._func_part[key] = self._new_participant("command", "command", "", False).id
            return pid
        if code.co_argcount and code.co_varnames[0] in ("self", "cls"):
            receiver = frame.f_locals.get(code.co_varnames[0])
            if code.co_varnames[0] == "cls" and isinstance(receiver, type):
                pid = self._obj_part.get(id(receiver))
                if pid is None:
                    pid = self._new_participant("class", receiver.__name__, "type", False).id
                    self._obj_part[id(receiver)] = pid
                    self._obj_refs[id(receiver)] = receiver
                return pid
            if receiver is not None:
                pid = self._track_object(receiver)
                if pid is not None:
                    return pid
        if node.kind in ("coroutine", "generator", "async generator"):
            p = self._new_participant(node.kind, node.name, node.kind, True)
            gen = getattr(frame, "f_generator", None)  # Python 3.14+
            if gen is not None:
                self._obj_refs[id(gen)] = gen
                _LABELS[id(gen)] = p.label
            return p.id
        key = (code.co_filename, code.co_firstlineno, node.name)
        pid = self._func_part.get(key)
        if pid is None:
            pid = self._func_part[key] = self._new_participant("function", node.name, "function", False).id
        return pid

    def _track_object(self, obj: object) -> int | None:
        pid = self._obj_part.get(id(obj))
        if pid is not None:
            return pid
        if len(self._obj_refs) >= self.max_objects:
            return None
        p = self._new_participant("object", type(obj).__name__, type(obj).__name__, True)
        self._obj_part[id(obj)] = p.id
        self._obj_refs[id(obj)] = obj
        _LABELS[id(obj)] = p.label
        p.initial = self._attrs_of(obj)
        self._obj_attrs[p.id] = dict(p.initial)
        return p.id

    def _is_user_instance(self, value: object) -> bool:
        """An instance of a class defined in your code (not stdlib, not ptpython)."""
        tp = type(value)
        known = self._user_types.get(tp)
        if known is not None:
            return known
        user = False
        if not isinstance(value, type) and getattr(tp, "__module__", "") == "__main__":
            user = True
        elif not isinstance(value, type):
            for attr in vars(tp).values():
                fn = getattr(attr, "__func__", attr)
                code = getattr(fn, "__code__", None)
                if code is not None and self._wanted(code):
                    user = True
                    break
        self._user_types[tp] = user
        return user

    def _attrs_of(self, obj: object) -> dict[str, str]:
        out: dict[str, str] = {}
        d = getattr(obj, "__dict__", None)
        names: list[str] = list(d) if isinstance(d, dict) else []
        for cls in type(obj).__mro__:
            slots = cls.__dict__.get("__slots__", ())
            names.extend([slots] if isinstance(slots, str) else list(slots))
        for name in names:
            if len(out) >= self.max_attrs:
                break
            if name.startswith("__") or name in out:
                continue
            try:
                value = d[name] if isinstance(d, dict) and name in d else getattr(obj, name)
            except Exception:
                continue  # unset slot, or a property that raises
            out[name] = safe_repr(value)
        return out

    def _scan_objects(self, frame: FrameType, node_id: int) -> tuple[int, ...]:
        """Diff the attributes of tracked objects the traced frames can see.

        Objects are checked when they are `self` or a local variable of a
        traced frame on the current stack. A change is attributed to the
        innermost such frame, which is the code that held the object while
        it changed, and is noticed at this step at the latest.
        """
        changed: list[int] = []
        seen: set[int] = set()
        index = len(self._events)
        f: FrameType | None = frame
        while f is not None:
            owner = node_id if f is frame else self._frame_node.get(f)
            if owner is not None and f.f_code.co_name != "<module>":
                line = self._last_line.get(f, f.f_lineno or 0)
                for var, value in list(f.f_locals.items())[:32]:
                    if isinstance(value, (int, float, str, bytes, bool, type(None))):
                        continue
                    pid = self._obj_part.get(id(value))
                    if pid is None and self._is_user_instance(value):
                        pid = self._track_object(value)
                    if pid is not None and var != "self":
                        held = self._participants[pid].held_as
                        where = (self._nodes[owner].name, var)
                        if len(held) < 8 and where not in held:
                            held.append(where)
                    if id(value) in seen or pid is None:
                        continue
                    seen.add(id(value))
                    if self._participants[pid].kind != "object":
                        continue
                    if self._diff_object(pid, value, index, owner, line):
                        changed.append(pid)
            f = f.f_back
        return tuple(changed)

    def _diff_object(self, pid: int, obj: object, index: int, during: int, line: int = 0) -> bool:
        new = self._attrs_of(obj)
        old = self._obj_attrs[pid]
        if new == old:
            return False
        for attr in list(old) + [a for a in new if a not in old]:
            if old.get(attr) != new.get(attr):
                self._changes.append(Change(index, pid, attr, old.get(attr), new.get(attr), during, line))
        self._obj_attrs[pid] = new
        return True

    # -- asyncio


    @staticmethod
    def _current_task_name() -> str | None:
        asyncio = sys.modules.get("asyncio")
        if asyncio is None:
            return None
        try:
            task = asyncio.current_task()
        except RuntimeError:  # No running loop.
            return None
        return task.get_name() if task is not None else None

    def _tasks_snapshot_if_outermost(
        self, frame: FrameType, value: object
    ) -> tuple[TaskState, ...] | None:
        """Snapshot all tasks when the outermost recorded coroutine suspends.

        Inner coroutines yield first and their awaiters re-yield; the last of
        them is where control returns to the event loop (possibly through
        library coroutines such as wait_for), so snapshot only there.
        """
        asyncio = sys.modules.get("asyncio")
        if asyncio is None:
            return None
        parent = self._nearest_recorded_ancestor(frame)
        if parent is not None and self._nodes[parent].is_async:
            return None
        try:
            current = asyncio.current_task()
            tasks = asyncio.all_tasks()
        except RuntimeError:  # No running loop: a plain generator, say.
            return None
        live = (tuple(_live_chain_names(frame, self._wanted)), safe_repr(value))
        states = []
        for t in tasks:
            st = _describe_task(t, current=t is current, wanted=self._wanted, live=live)
            if st is not None:
                states.append(st)
        states.sort(key=lambda st: st.name)
        return tuple(states)


def _live_chain_names(frame: FrameType, wanted) -> list[str]:
    names: list[str] = []
    f: FrameType | None = frame
    while f is not None and f.f_code.co_flags & (_CO_COROUTINE | _CO_ASYNC_GENERATOR):
        names.append(getattr(f.f_code, "co_qualname", f.f_code.co_name))
        if not wanted(f.f_code):
            names.pop()
        f = f.f_back
    names.reverse()
    return names


def _describe_task(
    task, current: bool, wanted, live: tuple[tuple[str, ...], str]
) -> TaskState | None:
    """Describe a task, or return None to hide it.

    The coroutine chain starts at the first coroutine that is user code, so
    tasks owned by the REPL itself are hidden and the REPL's wrapper
    coroutines are trimmed from the task running your command.

    For the task suspending right now, coroutines above the yielding frame
    are still executing and report cr_await = None, so the walk can stop
    early. `live` (chain from the frame stack, awaited repr) is used then.
    """
    if task.done():
        state = "cancelled" if task.cancelled() else "done"
    elif current:
        state = "running"
    else:
        coro = task.get_coro()
        try:
            created = inspect.getcoroutinestate(coro) == inspect.CORO_CREATED
        except (TypeError, AttributeError):
            created = False
        state = "not started" if created else "waiting"
    chain: list[str] = []
    waiting_on = ""
    complete = True
    obj = task.get_coro()
    seen = 0
    while obj is not None and seen < 32:
        seen += 1
        code = getattr(obj, "cr_code", None) or getattr(obj, "gi_code", None)
        if code is None:
            name = type(obj).__name__
            # A Future's awaitable is an internal iterator type.
            waiting_on = "<Future pending>" if name == "FutureIter" else safe_repr(obj)
            break
        if chain or wanted(code):
            chain.append(getattr(code, "co_qualname", code.co_name))
        nxt = getattr(obj, "cr_await", None)
        if nxt is None:
            nxt = getattr(obj, "gi_yieldfrom", None)
        if nxt is None and getattr(obj, "cr_running", False):
            complete = False
        obj = nxt
    if current and not complete and live[0]:
        chain, waiting_on = list(live[0]), live[1]
    if not chain:
        return None
    return TaskState(task.get_name(), state, tuple(chain), waiting_on if chain else "")
