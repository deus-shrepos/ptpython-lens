"""Execution trace recorder for ptpython.

Records what a command or block does: every call, return, exception, and every
suspend/resume of coroutines and generators, with the call stack, the top
frame's locals, and a snapshot of asyncio tasks whenever a task hands control
back to the event loop.  It also supports opt-in lines, bytecode, C calls and
tracemalloc memory snapshots; all threads that run while it is active; focus
lists for selected libraries; watchpoints; conditional tracepoints; and stop
conditions.

Built on sys.monitoring (Python 3.12+), which reports yields, resumes, returns
and unwinds as distinct events and costs nothing for code it has been told to
ignore. Only code outside the standard library and site-packages is recorded
by default, so the trace shows your code rather than asyncio internals.

Limitations
  - Events from different threads are interleaved into one sequence; lock and
    queue waits between threads are not inferred.
  - Values are shown with reprlib, so large or exotic objects are truncated;
    a larger representation (up to 20,000 characters) is kept for the viewer's
    value pager. repr() runs your __repr__ methods; tracing is suspended while
    it does.
  - Stops recording after max_events and marks the trace as truncated.
  - Costs roughly 5-10 microseconds per recorded event, so tight loops in
    your own code run hundreds of times slower while traced. Library code is
    switched off after its first event unless focused, and runs close to full
    speed.
  - Watchpoint/tracepoint/stop-condition expressions are a restricted AST
    subset and calls are limited to whitelisted builtins, but attribute
    access, subscripts, comparisons and builtins can still run user-defined
    methods (properties, __getattr__, __eq__, __len__, __iter__, ...).  They
    are a convenience for your own code, not a sandbox for hostile objects.
  - Stop conditions stop the recording, not the traced program.
  - A tracepoint with action "pause" enters pdb in a TTY (or a custom
    pause_handler); it blocks the traced program while at the prompt.
  - Compile timing wraps builtins.compile while the event tracer is active;
    os audit is Python-visible actions, not raw syscalls (import a strace log
    with trace_native.py for those).  Native CPython C stacks live in
    trace_cstacks.py and are sampled by TraceSession with perf around a
    recording; Trace.c_stacks carries the samples.
"""

from __future__ import annotations

import ast
import builtins
import dis
import fnmatch
import importlib.util
import inspect
import linecache
import operator
import os
import re
import reprlib
import sys
import sysconfig
import threading
import time
import tracemalloc
from dataclasses import dataclass, field
from types import CodeType, FrameType, FunctionType, MethodType

__all__ = [
    "TraceSettings", "TracePoint", "MemoryStat", "MemoryReport", "CompileEvent",
    "OsEvent", "CFrame", "CStackSample", "CStackProfile", "Change", "Event",
    "Node", "Participant", "TaskState", "Trace", "Tracer", "SUPPORTED",
    "is_repl_filename", "safe_repr", "compile_condition", "safe_eval",
    "DEFAULT_AUDIT_PATTERNS",
]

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


# ------------------------------------------------------------ safe expressions
#
# Watchpoints, tracepoint conditions and stop conditions are evaluated inside
# user frames.  They must not be able to call arbitrary functions.  This small
# AST interpreter supports names, attributes, subscripts, literals, boolean and
# arithmetic expressions, comparisons and a handful of pure builtins.

_SAFE_CALLS = {
    "len": len, "str": str, "repr": repr, "bool": bool, "int": int,
    "float": float, "abs": abs, "min": min, "max": max, "sum": sum,
    "any": any, "all": all, "sorted": sorted, "tuple": tuple, "list": list,
    "set": set, "dict": dict, "round": round,
}
_SAFE_NAMES = {"True": True, "False": False, "None": None}
_BINOPS = {
    ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
    ast.Div: operator.truediv, ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod, ast.Pow: operator.pow, ast.BitAnd: operator.and_,
    ast.BitOr: operator.or_, ast.BitXor: operator.xor,
    ast.LShift: operator.lshift, ast.RShift: operator.rshift,
}
_UNARY = {ast.UAdd: operator.pos, ast.USub: operator.neg, ast.Not: operator.not_}
_COMPARE = {
    ast.Eq: operator.eq, ast.NotEq: operator.ne, ast.Lt: operator.lt,
    ast.LtE: operator.le, ast.Gt: operator.gt, ast.GtE: operator.ge,
    ast.Is: operator.is_, ast.IsNot: operator.is_not, ast.In: lambda a, b: a in b,
    ast.NotIn: lambda a, b: a not in b,
}


def _check_expression(tree: ast.AST) -> None:
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr.startswith("__"):
            raise ValueError("dunder attributes are not allowed in a condition")
        if isinstance(node, (
            ast.Expression, ast.Name, ast.Load, ast.Attribute, ast.Subscript,
            ast.Constant, ast.Tuple, ast.List, ast.Set, ast.Dict, ast.Slice,
            ast.UnaryOp, ast.BinOp, ast.BoolOp, ast.Compare, ast.IfExp,
            ast.And, ast.Or,
        )):
            continue
        if isinstance(node, ast.Call):
            if not isinstance(node.func, ast.Name) or node.func.id not in _SAFE_CALLS:
                raise ValueError("only these builtin calls are allowed: "
                                 + ", ".join(sorted(_SAFE_CALLS)))
            if node.keywords:
                raise ValueError("keyword arguments are not allowed in conditions")
            # sorted/min/max take an optional key function positionally; do
            # not let a condition smuggle in a callable that way.
            if node.func.id in ("sorted", "min", "max") and len(node.args) != 1:
                raise ValueError(f"{node.func.id}() takes exactly one argument in a condition")
            continue
        if type(node) in _BINOPS or type(node) in _UNARY or type(node) in _COMPARE:
            continue
        raise ValueError(f"{type(node).__name__} is not allowed in a condition")


def compile_condition(expression: str) -> ast.Expression:
    """Validate and parse a watchpoint/tracepoint/stop expression.

    The returned AST is evaluated by ``_eval_node`` rather than Python's
    ``eval``: that keeps callable names bound to the whitelist even if a
    traced frame has a local variable with the same name.
    """
    expression = expression.strip()
    if not expression:
        raise ValueError("empty condition")
    tree = ast.parse(expression, mode="eval")
    _check_expression(tree)
    return tree


def _eval_node(node: ast.AST, frame: FrameType):
    if isinstance(node, ast.Expression):
        return _eval_node(node.body, frame)
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.Name):
        name = node.id
        # The safe callables and constants must not be shadowable by traced
        # variables: at security boundary it is the whitelist, not the
        # environment, that decides what ``len(foo)`` means.
        if name in _SAFE_CALLS:
            return _SAFE_CALLS[name]
        if name in _SAFE_NAMES:
            return _SAFE_NAMES[name]
        if name in frame.f_locals:
            return frame.f_locals[name]
        if name in frame.f_globals:
            return frame.f_globals[name]
        raise NameError(name)
    if isinstance(node, ast.Attribute):
        return getattr(_eval_node(node.value, frame), node.attr)
    if isinstance(node, ast.Subscript):
        value = _eval_node(node.value, frame)
        if isinstance(node.slice, ast.Slice):
            lower = _eval_node(node.slice.lower, frame) if node.slice.lower is not None else None
            upper = _eval_node(node.slice.upper, frame) if node.slice.upper is not None else None
            step = _eval_node(node.slice.step, frame) if node.slice.step is not None else None
            return value[slice(lower, upper, step)]
        return value[_eval_node(node.slice, frame)]
    if isinstance(node, ast.Tuple):
        return tuple(_eval_node(e, frame) for e in node.elts)
    if isinstance(node, ast.List):
        return [_eval_node(e, frame) for e in node.elts]
    if isinstance(node, ast.Set):
        return {_eval_node(e, frame) for e in node.elts}
    if isinstance(node, ast.Dict):
        return {_eval_node(k, frame): _eval_node(v, frame) for k, v in zip(node.keys, node.values)}
    if isinstance(node, ast.UnaryOp):
        return _UNARY[type(node.op)](_eval_node(node.operand, frame))
    if isinstance(node, ast.BinOp):
        return _BINOPS[type(node.op)](_eval_node(node.left, frame), _eval_node(node.right, frame))
    if isinstance(node, ast.BoolOp):
        if isinstance(node.op, ast.And):
            value = True
            for item in node.values:
                value = _eval_node(item, frame)
                if not value:
                    return value
            return value
        value = False
        for item in node.values:
            value = _eval_node(item, frame)
            if value:
                return value
        return value
    if isinstance(node, ast.Compare):
        left = _eval_node(node.left, frame)
        for op, right_node in zip(node.ops, node.comparators):
            right = _eval_node(right_node, frame)
            if not _COMPARE[type(op)](left, right):
                return False
            left = right
        return True
    if isinstance(node, ast.IfExp):
        return _eval_node(node.body if _eval_node(node.test, frame) else node.orelse, frame)
    if isinstance(node, ast.Call):
        return _SAFE_CALLS[node.func.id](*(_eval_node(arg, frame) for arg in node.args))
    raise ValueError(f"{type(node).__name__} is not allowed in a condition")


def safe_eval(expression: str, frame: FrameType):
    """Evaluate a validated condition in a frame.

    Calls are limited to builtins on the whitelist.  This is not a sandbox
    against hostile objects: attribute access, subscripts, comparisons and
    builtins can still run user-defined methods such as ``__getattr__``,
    ``__eq__``, ``__len__`` or ``__iter__``.
    """
    return _eval_compiled(compile_condition(expression), frame)


def _eval_compiled(tree: ast.Expression, frame: FrameType):
    return _eval_node(tree, frame)


def _location_matches(rule: re.Match, filename: str, line: int) -> bool:
    if int(rule.group(2)) != line:
        return False
    base = filename if filename.startswith("<") else os.path.basename(filename)
    return fnmatch.fnmatchcase(base, rule.group(1)) or fnmatch.fnmatchcase(filename, rule.group(1))


@dataclass(slots=True, frozen=True)
class TracePoint:
    """A marked point in code, optionally conditional.

    pattern is a function qualified name or a ``filename:line`` location.
    action is "mark" (show it as a marked step), "log" (annotate the step),
    "stop" (end the recording here) or "pause" (enter pdb at the event's
    frame).  A condition, when given, is a safe expression evaluated in the
    event's frame.
    """

    pattern: str
    action: str = "mark"
    condition: str = ""

    def __post_init__(self) -> None:
        if self.action not in ("mark", "log", "stop", "pause"):
            raise ValueError("tracepoint action must be mark, log, stop or pause")
        if self.condition:
            compile_condition(self.condition)


@dataclass(slots=True)
class MemoryStat:
    """One line's net allocation during a recording."""

    filename: str
    line: int
    size: int
    count: int


@dataclass(slots=True)
class MemoryReport:
    """Net Python allocations while a command ran (from tracemalloc)."""

    stats: tuple[MemoryStat, ...]
    peak: int
    current: int
    # Approximate net bytes observed while each asyncio task / main thread
    # had control, sampled at outermost suspensions.
    by_task: dict[str, int] = field(default_factory=dict)


DEFAULT_AUDIT_PATTERNS = (
    "open", "os.*", "shutil.*", "tempfile.*", "subprocess.Popen", "socket.*",
    "http.client.connect", "urllib.Request", "ctypes.*", "winreg.*",
    "msvcrt.*", "syslog.*", "webbrowser.*",
)

# sys.addaudithook cannot be undone.  Install one dispatcher for the whole
# process; it only forwards while a Tracer is active and opt-in audit is on.
_AUDIT_HOOK_INSTALLED = False
_AUDIT_TRACER = None


def _audit_hook(event, args) -> None:
    tracer = _AUDIT_TRACER
    if tracer is not None:
        try:
            tracer._on_audit(event, args)
        except Exception:
            # An audit hook runs underneath arbitrary interpreter operations
            # and must never break the interpreter or the traced program.
            pass


def _ensure_audit_hook() -> None:
    global _AUDIT_HOOK_INSTALLED
    if not _AUDIT_HOOK_INSTALLED:
        sys.addaudithook(_audit_hook)
        _AUDIT_HOOK_INSTALLED = True


@dataclass(slots=True)
class CompileEvent:
    """One call to compile() while the recorder was active."""

    t_ns: int
    dur_ns: int
    filename: str
    mode: str
    source_chars: int
    source_preview: str
    bytecode_size: int
    thread: str
    failed: str | None = None


@dataclass(slots=True)
class OsEvent:
    """A Python-visible OS action (audit) or an imported native syscall.

    source is "audit" for sys.addaudithook events and "syscall" for events
    imported from strace/perf/bpftrace. Times use the trace's monotonic
    perf_counter_ns clock.
    """

    t_ns: int
    source: str
    name: str
    args: str
    result: str = ""
    dur_ns: int | None = None
    thread: str = ""
    node: int = -1  # Python call node active when seen, when known
    step: int = -1  # Python event index when seen/nearest, when known


@dataclass(slots=True)
class CFrame:
    """One native (C/C++) stack frame, as symbolized by perf."""

    name: str
    module: str = ""
    address: str = ""


@dataclass(slots=True)
class CStackSample:
    """A perf sample with a CPython/native C call stack."""

    t_ns: int
    tid: int
    comm: str
    frames: tuple[CFrame, ...] = ()  # outermost -> innermost (leaf last)
    node: int = -1
    step: int = -1


@dataclass(slots=True)
class CStackProfile:
    """Native C-stack samples imported from perf, or sampled live by perf."""

    samples: list[CStackSample] = field(default_factory=list)
    frequency: int | None = None
    source: str = "perf"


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
                 bytecode: bool = False, suppress=(), max_events: int = 50_000,
                 focus=(), watchpoints=(), tracepoints=(), stop_conditions=(),
                 mode: str = "events", memory: bool = False,
                 sample_interval_ms: float = 5.0, include_libraries: bool = False,
                 library_stubs: bool = False, audit: bool = False,
                 audit_patterns=None, c_stacks: bool = False,
                 perf_hz: int = 99) -> None:
        self.c_calls = c_calls
        self.lines = lines
        self.bytecode = bytecode
        self.suppress: list[str] = list(suppress)
        self.max_events = max_events
        # Additional modules/packages to trace, even if they live in the
        # standard library or site-packages.  Patterns are module names or
        # filename globs.
        self.focus: list[str] = list(focus)
        self.watchpoints: list[str] = []
        for expression in watchpoints:
            self.add_watch(expression)
        self.tracepoints: list[TracePoint] = list(tracepoints)
        self.stop_conditions: list[str] = []
        for condition in stop_conditions:
            self.stop_when(condition)
        if mode not in ("events", "sample", "both"):
            raise ValueError("mode must be events, sample or both")
        self.mode = mode
        self.memory = memory
        self.sample_interval_ms = sample_interval_ms
        self.include_libraries = include_libraries
        # Record library calls as call/return stubs without line-level work;
        # the viewer can then focus a selected library module for the next run.
        self.library_stubs = library_stubs
        # Python-visible OS-facing audited actions (sys.addaudithook).
        self.audit = audit
        self.audit_patterns: tuple[str, ...] = (
            tuple(audit_patterns) if audit_patterns is not None
            else DEFAULT_AUDIT_PATTERNS
        )
        # Sample CPython/native C stacks with perf (Linux/WSL) around each
        # recording.  Perf is an external tool; no-op with a trace error when
        # it is unavailable.  perf_hz is the sampling frequency.
        self.c_stacks = c_stacks
        self.perf_hz = perf_hz
        # Set by the REPL/session that owns this settings object, so
        # `with tracing.record():` works at the prompt.
        self.session = None

    # -- suppression / focus
    def add(self, pattern: str) -> None:
        pattern = pattern.strip()
        if pattern and pattern not in self.suppress:
            self.suppress.append(pattern)

    def remove(self, pattern: str) -> None:
        if pattern in self.suppress:
            self.suppress.remove(pattern)

    def focus_on(self, pattern: str) -> None:
        pattern = pattern.strip()
        if pattern and pattern not in self.focus:
            self.focus.append(pattern)

    def unfocus(self, pattern: str) -> None:
        if pattern in self.focus:
            self.focus.remove(pattern)

    # -- watchpoints, tracepoints, stop conditions
    def add_watch(self, expression: str) -> None:
        expression = expression.strip()
        if not expression:
            return
        compile_condition(expression)
        if expression not in self.watchpoints:
            self.watchpoints.append(expression)

    def remove_watch(self, expression: str) -> None:
        expression = expression.strip()
        if expression in self.watchpoints:
            self.watchpoints.remove(expression)

    def tracepoint(self, pattern: str, condition: str = "", action: str = "mark") -> TracePoint:
        point = TracePoint(pattern.strip(), action, condition.strip())
        self.tracepoints.append(point)
        return point

    def remove_tracepoint(self, pattern: str) -> None:
        self.tracepoints = [t for t in self.tracepoints if t.pattern != pattern.strip()]

    def stop_when(self, condition: str) -> None:
        condition = condition.strip()
        if not condition:
            return
        compile_condition(condition)
        if condition not in self.stop_conditions:
            self.stop_conditions.append(condition)

    def clear_stop_conditions(self) -> None:
        self.stop_conditions.clear()

    def levels(self) -> tuple[str, ...]:
        return ("calls",) + tuple(
            name for name, on in (("C calls", self.c_calls), ("lines", self.lines),
                                  ("bytecode", self.bytecode), ("memory", self.memory),
                                  ("OS audit", self.audit)) if on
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
        bits = [f"tracing: {self.mode} mode; records {on}; suppresses {sup}"]
        if self.audit:
            bits.append("  audit: " + ", ".join(self.audit_patterns))
        if self.c_stacks:
            bits.append(f"  C stacks: perf at {self.perf_hz} Hz (Linux/WSL)")
        if self.focus:
            bits.append("  focus: " + ", ".join(self.focus))
        if self.watchpoints:
            bits.append("  watch: " + ", ".join(self.watchpoints))
        if self.tracepoints:
            bits.append("  points: " + ", ".join(
                f"{t.action} {t.pattern}" + (f" if {t.condition}" if t.condition else "")
                for t in self.tracepoints))
        if self.stop_conditions:
            bits.append("  stop when: " + "; ".join(self.stop_conditions))
        bits.append("  set: tracing.c_calls / lines / bytecode / memory / audit / c_stacks / mode = ...")
        bits.append("  tracing.add(...), tracing.add_watch(...), tracing.tracepoint(...), "
                    "tracing.focus_on(...), or S in the F7 viewer")
        return "\n".join(bits)

    # Short aliases for interactive use.
    watch = add_watch
    unwatch = remove_watch
    focus_module = focus_on

    def record(self, label: str | None = None):
        """``with tracing.record():`` captures a block of code."""
        if self.session is None:
            raise RuntimeError("this TraceSettings is not attached to a tracing session")
        return self.session.record(label)

    def close(self) -> None:
        if self.session is not None:
            self.session.close()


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
    thread: str = ""  # label of the thread that ran this call
    stub: bool = False  # a library call recorded only as a boundary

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
    waiting_on_task: str = ""  # asyncio task name it is awaiting, when known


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
    thread: str = ""  # label of the thread this event ran in
    # Annotations from watches, tracepoints, stop conditions and the viewer:
    # ("watch task.state: 'ready' -> 'running'", "point Kernel.spawn", ...).
    marks: tuple[str, ...] = ()
    full: str = ""  # less-truncated value for the viewer's value pager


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
    watches: tuple[str, ...] = ()
    watch_initial: dict[str, str] = field(default_factory=dict)
    stop_reason: str | None = None
    rule_errors: int = 0  # watch/stop expressions that did not resolve in a frame
    # (kept separate from internal_errors, which means a tracer bug)
    threads: tuple[str, ...] = ()
    memory: MemoryReport | None = None
    sampling: object | None = None
    # Viewer annotations.  The viewer edits a copy and copies these back when
    # it closes, so a stored trace stays reusable.
    bookmarks: tuple[int, ...] = ()
    notes: dict[int, str] = field(default_factory=dict)
    # Source text for pseudo-files such as <repl-3>; real files are read from
    # disk.  Saved so a trace opened in a later process still shows its source.
    sources: dict[str, tuple[str, ...]] = field(default_factory=dict)
    compile_events: list[CompileEvent] = field(default_factory=list)
    os_events: list[OsEvent] = field(default_factory=list)
    # Native C stacks (perf) sampled or imported for this trace.  None means
    # none were requested/available; c_stack_error explains a failed attempt.
    c_stacks: CStackProfile | None = None
    c_stack_error: str = ""
    # Wall-clock ns at start; used to align external syscall traces with the
    # monotonic perf_counter_ns clock used by the Python events.
    wall_start_ns: int = 0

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


def _make_long_repr() -> reprlib.Repr:
    r = _LabelRepr()
    r.maxstring = 2000
    r.maxother = 2000
    r.maxlist = r.maxtuple = r.maxset = r.maxfrozenset = r.maxdeque = 100
    r.maxdict = 100
    r.maxlevel = 5
    return r


_long_repr = _make_long_repr()


def safe_repr(value: object) -> str:
    try:
        label = _LABELS.get(id(value))
        if label is not None:
            return label
        return _ADDRESS.sub("", _repr.repr(value))
    except Exception as e:  # A user __repr__ that raises must not break us.
        return f"<repr failed: {type(e).__name__}>"


def safe_repr_long(value: object) -> str:
    """A larger representation kept for the viewer's value pager."""
    try:
        label = _LABELS.get(id(value))
        if label is not None:
            return label
        text = _ADDRESS.sub("", _long_repr.repr(value))
        return text if len(text) <= 20_000 else text[:20_000] + "…"
    except Exception as e:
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


def _focus_roots(patterns: tuple[str, ...]) -> tuple[str, ...]:
    """Resolve module names in a focus list to files or package directories."""
    roots: list[str] = []
    for pattern in patterns:
        if not pattern or any(ch in pattern for ch in "*?[") or os.sep in pattern or "/" in pattern:
            continue
        try:
            spec = importlib.util.find_spec(pattern)
        except (ImportError, AttributeError, ValueError):
            spec = None
        if spec is None:
            continue
        if spec.submodule_search_locations:
            roots.extend(os.path.realpath(p) for p in spec.submodule_search_locations)
        elif spec.origin and not spec.origin.startswith("<"):
            roots.append(os.path.realpath(spec.origin))
    return tuple(dict.fromkeys(roots))


class _CodeFilter:
    """Decides, once per code object, whether it is welcome in a trace.

    By default only user code is recorded.  ``focus`` adds selected library
    modules or packages (matched by import name or filename glob);
    ``include_libraries`` adds every library.
    """

    def __init__(self, include_libraries: bool, exclude_files: frozenset[str],
                 focus: tuple[str, ...] = (), library_stubs: bool = False) -> None:
        self.include_libraries = include_libraries
        self.focus = tuple(focus)
        self.library_stubs = library_stubs
        self._focus_roots = _focus_roots(self.focus)
        self._roots = _library_roots()
        self._excluded = exclude_files | {os.path.realpath(__file__)}
        self._cache: dict[CodeType, bool] = {}
        self._stub_paths: set[str] = set()
        self._stub_codes: set[CodeType] = set()

    def is_stub(self, code: CodeType) -> bool:
        return code in self._stub_codes

    def _focused(self, path: str) -> bool:
        if not self.focus:
            return False
        for root in self._focus_roots:
            if path == root or path.startswith(root + os.sep):
                return True
        base = os.path.basename(path)
        return any(
            fnmatch.fnmatchcase(path, pattern) or fnmatch.fnmatchcase(base, pattern)
            for pattern in self.focus
        )

    def __call__(self, code: CodeType) -> bool:
        try:
            return self._cache[code]
        except KeyError:
            pass
        wanted = self._decide(code.co_filename)
        self._cache[code] = wanted
        if wanted and self.library_stubs and self._stub_paths:
            filename = code.co_filename
            if not filename.startswith("<") and os.path.realpath(filename) in self._stub_paths:
                self._stub_codes.add(code)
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
        if self._focused(path) or self.include_libraries:
            return True
        if any(path == root or path.startswith(root + os.sep) for root in self._roots):
            if self.library_stubs:
                self._stub_paths.add(path)
                return True
            return False
        return True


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
        pause_handler=None,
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
        self._lock = threading.RLock()
        self._busy_local = threading.local()
        # Called with the traced frame for tracepoints with action="pause".
        # The default enters pdb only when a real terminal is attached, so
        # scripts and tests cannot accidentally hang.
        self.pause_handler = pause_handler or self._default_pause

    @staticmethod
    def _default_pause(frame: FrameType) -> None:
        try:
            if not sys.stdin.isatty():
                return
        except Exception:
            return
        import pdb

        pdb.Pdb().set_trace(frame)

    # -- public API

    def start(self, source: str, force_lines: bool = False) -> None:
        if not SUPPORTED:
            raise RuntimeError("tracing needs Python 3.12 or newer")
        if self._started:
            raise RuntimeError("a trace is already being recorded")

        self._source = source
        self._thread = threading.get_ident()
        self._wanted = _CodeFilter(
            self.include_libraries or getattr(self.settings, "include_libraries", False),
            self.exclude_files, tuple(self.settings.focus),
            bool(getattr(self.settings, "library_stubs", False)),
        )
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
        self._truncated = False
        self._errors = 0
        self._rule_errors = 0
        self._stop_reason: str | None = None
        self._threads: list[str] = []
        self._compile_events: list[CompileEvent] = []
        self._os_events: list[OsEvent] = []
        self._compile_original = None
        self._compile_wrapper = None
        # Settings are copied so changes during a recording apply to the next.
        st = self.settings
        self._rules = TraceSettings(
            st.c_calls, st.lines, st.bytecode, st.suppress, st.max_events,
            st.focus, st.watchpoints, st.tracepoints, st.stop_conditions,
            st.mode, st.memory, st.sample_interval_ms,
            getattr(st, "include_libraries", False),
            getattr(st, "library_stubs", False),
            getattr(st, "audit", False),
            getattr(st, "audit_patterns", DEFAULT_AUDIT_PATTERNS),
        )
        if force_lines:
            self._rules.lines = True
        self.max_events = st.max_events
        self._has_rules = bool(
            self._rules.suppress or self._rules.watchpoints
            or self._rules.tracepoints or self._rules.stop_conditions
        )
        self._func_rules: dict[CodeType, str | None] = {}
        self._supp_frames: set[FrameType] = set()
        self._supp_counts: dict[str, int] = {}
        self._c_stacks: dict[int, list[tuple[FrameType, int, int]]] = {}
        self._ops: dict[CodeType, dict[int, str]] = {}
        self._last_line: dict[FrameType, int] = {}  # frame -> last line executed
        self._watch_values: dict[tuple[str, CodeType], str] = {}
        self._watch_initial: dict[str, str] = {}
        self._pending_stop: str | None = None
        self._pending_pause: FrameType | None = None
        self._watch_codes = {expr: compile_condition(expr) for expr in self._rules.watchpoints}
        self._stop_codes = {expr: compile_condition(expr) for expr in self._rules.stop_conditions}
        self._point_codes = {
            (t.pattern, t.condition): compile_condition(t.condition)
            for t in self._rules.tracepoints if t.condition
        }
        self._start_ns = time.perf_counter_ns()
        self._wall_start_ns = time.time_ns()
        # Memory recording must start before monitoring does so its own
        # allocations (and the snapshot below) are not part of the command.
        self._memory_started = False
        self._memory_base = None
        if self._rules.memory and tracemalloc.is_tracing() is False:
            tracemalloc.start()
            self._memory_started = True
        self._memory_task_bytes: dict[str, int] = {}
        self._memory_task_last = 0
        if self._rules.memory:
            self._memory_base = tracemalloc.take_snapshot()
            try:
                self._memory_task_last = tracemalloc.get_traced_memory()[0]
            except Exception:
                self._memory_task_last = 0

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
        self._install_compile_timer()
        if self._rules.audit:
            global _AUDIT_TRACER
            _ensure_audit_hook()
            _AUDIT_TRACER = self

    # -- compile() cost and audit-hook OS events

    def _install_compile_timer(self) -> None:
        original = builtins.compile
        self._compile_original = original

        def timed_compile(*args, **kwargs):
            start = time.perf_counter_ns()
            try:
                code = original(*args, **kwargs)
            except BaseException as exc:
                self._record_compile(args, kwargs, start, None, exc)
                raise
            self._record_compile(args, kwargs, start, code, None)
            return code

        self._compile_wrapper = timed_compile
        builtins.compile = timed_compile

    def _restore_compile_timer(self) -> None:
        if self._compile_original is not None and builtins.compile is self._compile_wrapper:
            builtins.compile = self._compile_original
        self._compile_original = None
        self._compile_wrapper = None

    def _record_compile(self, args, kwargs, start, code, error) -> None:
        if not self._active or getattr(self._busy_local, "busy", False):
            return
        try:
            source = args[0] if args else kwargs.get("source", "")
            filename = args[1] if len(args) > 1 else kwargs.get("filename", "")
            mode = args[2] if len(args) > 2 else kwargs.get("mode", "")
            if isinstance(source, str):
                chars = len(source)
                preview = (source.strip().splitlines() or [""])[0][:100]
            else:
                chars = 0
                preview = f"<{type(source).__name__}>"
            bytecode_size = len(code.co_code) if isinstance(code, CodeType) else 0
            dur = time.perf_counter_ns() - start
            record = CompileEvent(
                t_ns=start, dur_ns=dur, filename=str(filename), mode=str(mode),
                source_chars=chars, source_preview=preview,
                bytecode_size=bytecode_size, thread=self._remember_thread(),
                failed=format_exception(error) if error is not None else None,
            )
            with self._lock:
                if self._active:
                    self._compile_events.append(record)
        except Exception:
            self._errors += 1

    def _on_audit(self, event, args) -> None:
        if not self._active or getattr(self._busy_local, "busy", False):
            return
        patterns = self._rules.audit_patterns
        if not any(fnmatch.fnmatchcase(event, p) for p in patterns):
            return
        with self._lock:
            if not self._active or getattr(self._busy_local, "busy", False):
                return
            self._busy_local.busy = True
            try:
                f = sys._getframe(1)
                node_id = -1
                while f is not None:
                    nid = self._frame_node.get(f)
                    if nid is not None:
                        node_id = nid
                        break
                    f = f.f_back
                if node_id < 0:
                    return
                parts = []
                for value in args:
                    try:
                        parts.append(safe_repr(value))
                    except Exception:
                        parts.append("<unrepresentable>")
                self._os_events.append(OsEvent(
                    t_ns=time.perf_counter_ns(), source="audit", name=event,
                    args=", ".join(parts),
                    thread=self._remember_thread(), node=node_id,
                    step=max(len(self._events) - 1, -1),
                ))
            except Exception:
                self._errors += 1
            finally:
                self._busy_local.busy = False

    def stop(self) -> Trace:
        # Other threads may still be inside callbacks when the command thread
        # finishes; wait for them before snapshotting/clearing the state.
        with self._lock:
            return self._stop_locked()

    def _stop_locked(self) -> Trace:
        if not self._started:
            raise RuntimeError("no trace is being recorded")
        self._release()
        memory = None
        if self._rules.memory:
            try:
                current = tracemalloc.take_snapshot()
                if self._memory_base is not None:
                    diff = current.compare_to(self._memory_base, "lineno")
                    stats = tuple(
                        MemoryStat(stat.traceback[0].filename, stat.traceback[0].lineno,
                                   stat.size_diff, stat.count_diff)
                        for stat in diff[:80] if stat.size_diff
                    )
                else:
                    stats = ()
                peak, live = tracemalloc.get_traced_memory()
                self._account_task_memory()
                memory = MemoryReport(stats, peak, live, dict(self._memory_task_bytes))
            except Exception:
                memory = None
            finally:
                if self._memory_started:
                    tracemalloc.stop()
        sources = {}
        for node in self._nodes:
            if node.filename.startswith("<") and node.filename not in sources:
                lines = linecache.getlines(node.filename)
                if lines:
                    sources[node.filename] = tuple(lines)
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
            watches=tuple(self._rules.watchpoints),
            watch_initial=dict(self._watch_initial),
            stop_reason=self._stop_reason,
            rule_errors=self._rule_errors,
            threads=tuple(self._threads),
            memory=memory,
            sources=sources,
            compile_events=list(self._compile_events),
            os_events=list(self._os_events),
            wall_start_ns=self._wall_start_ns,
        )
        self._supp_frames = set()
        self._c_stacks = {}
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
        global _AUDIT_TRACER
        self._started = self._active = False
        if _AUDIT_TRACER is self:
            _AUDIT_TRACER = None
        self._restore_compile_timer()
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
        if not self._active or getattr(self._busy_local, "busy", False):
            return None
        if not self._wanted(code):
            return sys.monitoring.DISABLE
        # 0 is _guard, 1 is the callback, 2 is the instrumented frame.
        return sys._getframe(2)

    @staticmethod
    def _thread_label() -> str:
        current = threading.current_thread()
        return f"{current.name}#{current.ident}"

    def _remember_thread(self) -> str:
        label = self._thread_label()
        if label not in self._threads:
            self._threads.append(label)
        return label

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
        if not self._active or getattr(self._busy_local, "busy", False):
            return
        stack = self._c_stacks.get(threading.get_ident())
        if not stack:
            return
        frame, at, index = stack[-1]
        if at != offset or sys._getframe(2) is not frame:
            return
        stack.pop()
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

    def _disable_monitoring(self) -> None:
        self._active = False
        if self._tool_id is not None:
            try:
                sys.monitoring.set_events(self._tool_id, 0)
            except Exception:
                pass

    def _request_stop(self, reason: str | None) -> None:
        if self._stop_reason is None and reason:
            self._stop_reason = reason
        self._disable_monitoring()

    def _rule_marks(self, frame: FrameType, code: CodeType, kind: str,
                    event: Event) -> tuple[str, ...]:
        """Evaluate watchpoints, tracepoints and stop conditions for an event."""
        marks: list[str] = []
        line = event.lines[-1] if event.lines else frame.f_lineno
        qualname = getattr(code, "co_qualname", code.co_name)

        # Watchpoints: a value that changed since the previous step.  They
        # are checked on every meaningful step, not on each bytecode op.
        if self._watch_codes and kind != "op":
            for expression, compiled in self._watch_codes.items():
                try:
                    raw = _eval_compiled(compiled, frame)
                except Exception:
                    # A watch like `task.state` simply does not apply to a
                    # frame without `task`; that is not a tracer failure.
                    self._rule_errors += 1
                    continue
                value = safe_repr(raw)
                # The same expression in two different functions refers to
                # different variables; never mix their value histories.
                key = (expression, code)
                if key not in self._watch_values:
                    self._watch_values[key] = value
                    self._watch_initial.setdefault(expression, value)
                    continue
                old = self._watch_values.get(key)
                if old != value:
                    marks.append(f"watch {expression}: {old} -> {value}")
                    self._watch_values[key] = value

        for point in self._rules.tracepoints:
            rule = _LOCATION.fullmatch(point.pattern)
            if rule:
                if kind not in ("call", "line"):
                    continue
                if not _location_matches(rule, code.co_filename, line):
                    continue
            else:
                if kind != "call" or not fnmatch.fnmatchcase(qualname, point.pattern):
                    continue
            if point.condition:
                try:
                    if not _eval_compiled(
                        self._point_codes[(point.pattern, point.condition)], frame
                    ):
                        continue
                except Exception:
                    self._rule_errors += 1
                    continue
            word = "log" if point.action == "log" else "point"
            marks.append(f"{word} {point.pattern}"
                         + (f" if {point.condition}" if point.condition else ""))
            if point.action == "stop":
                self._pending_stop = f"tracepoint {point.pattern}"
            elif point.action == "pause":
                self._pending_pause = frame

        if self._stop_codes and kind != "op":
            for expression, compiled in self._stop_codes.items():
                try:
                    hit = _eval_compiled(compiled, frame)
                except Exception:
                    self._rule_errors += 1
                    continue
                if hit:
                    self._pending_stop = f"condition: {expression}"
                    marks.append(f"stop {expression}")
                    break
        return tuple(marks)

    def _record(self, frame: FrameType, code: CodeType, kind: str, value) -> None:
        with self._lock:
            if not self._active or getattr(self._busy_local, "busy", False):
                return
            self._busy_local.busy = True
            self._pending_stop = None
            self._pending_pause = None
            try:
                if len(self._events) >= self.max_events:
                    self._truncated = True
                    self._disable_monitoring()
                    return
                if self._has_rules and self._suppressed(frame, code, kind):
                    return
                if kind in ("ccall", "line", "op") and self._wanted.is_stub(code):
                    return
                if kind in ("ccall", "line", "op"):
                    self._record_detail(frame, code, kind, value)
                else:
                    self._record_inner(frame, code, kind, value)
                if self._pending_pause is not None and self._active:
                    self.pause_handler(self._pending_pause)
                if self._pending_stop is not None:
                    self._request_stop(self._pending_stop)
            except Exception:
                self._errors += 1
            finally:
                self._busy_local.busy = False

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
        full = ""
        tasks = None
        origin = None
        if kind == "call":
            text = node.args
        elif kind == "return":
            node.result = text = safe_repr(value)
            full = safe_repr_long(value)
            node.end_ns = now
        elif kind == "yield":
            node.suspensions += 1
            text = safe_repr(value)
            full = safe_repr_long(value)
            if node.is_async:
                tasks = self._tasks_snapshot_if_outermost(frame, value)
        elif kind == "raise":
            text = format_exception(value)
            full = text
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
            full = text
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
            locals=() if node.stub else self._locals_of(frame),
            task=self._current_task_name(),
            tasks=tasks,
            origin=origin,
            changed=changed,
            via=frame.f_back is not None and frame.f_back not in self._frame_node,
            thread=self._remember_thread(), full=full,
        )
        event.marks = self._rule_marks(frame, code, kind, event)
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
            offset=offset, thread=self._remember_thread(), full=text,
        )
        event.marks = self._rule_marks(frame, code, kind, event)
        self._events.append(event)
        if kind == "ccall":
            self._c_stacks.setdefault(threading.get_ident(), []).append(
                (frame, offset, len(self._events) - 1))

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
            thread=self._remember_thread(),
            stub=self._wanted.is_stub(code),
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
        if node.stub:
            key = (code.co_filename, code.co_firstlineno, node.name)
            pid = self._func_part.get(key)
            if pid is None:
                pid = self._func_part[key] = self._new_participant(
                    "function", node.name, "function", False).id
            return pid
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
            if (
                owner is not None and f.f_code.co_name != "<module>"
                and not self._nodes[owner].stub
            ):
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

    def _account_task_memory(self) -> None:
        if not self._rules.memory:
            return
        try:
            current = tracemalloc.get_traced_memory()[0]
        except Exception:
            return
        delta = current - self._memory_task_last
        self._memory_task_last = current
        if not delta:
            return
        name = self._current_task_name() or self._thread_label()
        self._memory_task_bytes[name] = self._memory_task_bytes.get(name, 0) + delta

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
        self._account_task_memory()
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
    waiting_on_task = ""
    complete = True
    # When a suspended task is directly awaiting another asyncio Task, its
    # private _fut_waiter points at that Task.  (The coroutine chain alone
    # stops at a FutureIter, which hides the task identity.)
    future_waiter = getattr(task, "_fut_waiter", None)
    if (
        future_waiter is not None and future_waiter is not task
        and hasattr(future_waiter, "get_name") and hasattr(future_waiter, "get_coro")
    ):
        try:
            waiting_on_task = future_waiter.get_name()
            waiting_on = f"<Task {waiting_on_task}>"
        except Exception:
            waiting_on_task = ""
    obj = task.get_coro()
    seen = 0
    while obj is not None and seen < 32:
        seen += 1
        if (
            not waiting_on_task and obj is not task
            and hasattr(obj, "get_name") and hasattr(obj, "get_coro")
        ):
            # Awaiting another asyncio task: remember who, so the viewer can
            # draw the real wait-for edge instead of guessing from timing.
            try:
                waiting_on_task = obj.get_name()
                waiting_on = f"<Task {waiting_on_task}>"
                break
            except Exception:
                pass
        code = getattr(obj, "cr_code", None) or getattr(obj, "gi_code", None)
        if code is None:
            name = type(obj).__name__
            # A Future's awaitable is an internal iterator type.
            if not waiting_on:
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
    return TaskState(task.get_name(), state, tuple(chain), waiting_on if chain else "",
                     waiting_on_task)
