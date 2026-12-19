"""Full-screen viewer for a recorded trace (see trace_recorder.py).

Views (number keys 1-9, 0, ! and @, or Tab):

Summary   What happened, in sentences: result, concurrency, time, errors,
          wait graph, compile cost, marks, and an outline of calls.
Tree      Every call nested under its caller with total and self time.
Steps     The event replay with source, bytecode, stack, locals and tasks.
Flow      A sequence diagram between objects, coroutines and tasks. Library
          stubs are hidden by default (u); n/N jump between attribute changes.
Objects   Attribute history and holders for your own objects.
Timeline  Task/thread lanes, awaits, wait-for edges and overlap.
Profile   Self and total time per function, sortable; compiler cost on top.
Source    Per-line hit/time heat map of a whole file.
Memory    Net allocations by line, with approximate values per task.
Flame     Inclusive sampled stack tree from tracing.mode = "sample"/"both".
OS        Audit actions and imported syscalls, with args, result and time.
C stacks  Perf samples with CPython-internal/native C call chains (@ key).

H is trace history, S is settings, V is the view chooser, ? is the
scrollable guide, v opens the value pager, B/a bookmark or note a step,
m shows marked steps, : jumps to a step/time, / filters with a regular
expression, and Ctrl-E links to the exception explorer. In Flow, M switches the
whole view to a left-to-right component architecture map. In Steps/Flow, P or
Space starts a replay from the selected row; Space pauses/resumes, +/- changes
speed, P exits, and Flow shows only the history up to the replay position.
"""

from __future__ import annotations

import base64
import copy
import dis
import fnmatch
import importlib.util
import linecache
import os
import re
import sys
from bisect import bisect_right
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from prompt_toolkit.application import Application
from prompt_toolkit.buffer import Buffer
from prompt_toolkit.filters import Condition
from prompt_toolkit.formatted_text import StyleAndTextTuples
from prompt_toolkit.key_binding import ConditionalKeyBindings, KeyBindings, merge_key_bindings
from prompt_toolkit.key_binding.key_processor import KeyPressEvent
from prompt_toolkit.keys import Keys
from prompt_toolkit.layout import ConditionalContainer, HSplit, Layout, VSplit, Window
from prompt_toolkit.layout.controls import BufferControl, FormattedTextControl
from prompt_toolkit.layout.dimension import Dimension
from prompt_toolkit.styles import Style

if TYPE_CHECKING:
    from trace_recorder import Event, Node, TaskState, Trace

__all__ = ["TraceViewer", "duration"]


def _load_pretty():
    """Load pretty.py from this directory, shared with the other viewers."""
    name = "_ptpython_config_pretty"
    module = sys.modules.get(name)
    if module is None:
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "pretty.py")
        spec = importlib.util.spec_from_file_location(name, path)
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
    return module


P = _load_pretty()
duration = P.duration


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

STYLE = Style.from_dict(
    {
        "header": "reverse",
        "tab": "",
        "tab.active": "noreverse bold",
        "footer": "#888888",
        "colhead": "#888888 underline",
        "sep": "#444444",
        "sel": "reverse",
        "dim": "#888888",
        "guide": "#555555",
        "title": "bold",
        "label": "#888888",
        "name": "bold",
        "value": "#5fafd7",
        "wait": "#af87d7",
        "error": "#ff5f5f",
        "error.strong": "#ff5f5f bold",
        "running": "#87af5f",
        "current": "#ffd75f bold",
        "changed": "#ffd75f",
        "lane.sel": "#ffd75f",
        "slow": "#ffd75f bold",
        "bar": "#5f87af",
        "time": "#888888",
        "filter": "#ffd75f",
        "kind.call": "#87af5f",
        "kind.return": "#5fafd7",
        "kind.yield": "#af87d7",
        "kind.resume": "#5fafaf",
        "kind.raise": "#ff5f5f",
        "kind.unwind": "#ff5f5f bold",
        "kind.ccall": "#87afaf",
        "kind.line": "#9e9e9e",
        "kind.op": "#767676",
        "hidden": "#ff875f",
        "turn": "#d7af5f bold",
        "active": "#d0d0d0 bold",
        "active.sel": "#ffd75f bold",
        "mark": "#ffd75f bold",
        "note": "#5fafd7",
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
        "map.command": "#ffd75f bold",
        "map.function": "#87af5f",
        "map.object": "#5fafd7",
        "map.coroutine": "#af87d7",
        "map.generator": "#af87d7",
        "map.loop": "#5fafaf",
        "map.line": "#5f5f5f",
        "map.label": "#b0b0b0",
        "map.state": "#d7af5f",
    }
)

# The order is the order of the numbered tabs.  0 selects the tenth view.
VIEWS = ("summary", "tree", "steps", "flow", "objects", "timeline", "profile",
         "source", "memory", "flame", "os", "cstacks")
VIEW_KEYS = {str(i + 1): name for i, name in enumerate(VIEWS[:9])}
VIEW_KEYS["0"] = VIEWS[9]
VIEW_KEYS["!"] = "os"
VIEW_KEYS["@"] = "cstacks"
PROFILE_SORTS = ("self", "total", "calls")
FILTERABLE = ("tree", "steps", "flow", "objects", "profile", "memory", "os",
              "cstacks")
EIGHTHS = " ▏▎▍▌▋▊▉"
REPLAY_SPEEDS = (0.25, 0.5, 1.0, 2.0, 4.0, 8.0, 16.0)
REPLAY_DEFAULT_SPEED = 1.0
REPLAY_MIN_DELAY = 0.05

FLOW_KIND_ORDER = ("call", "resume", "yield", "return", "unwind", "raise")
FLOW_KIND_PLURALS = {
    "call": "calls",
    "resume": "resumes",
    "yield": "yields",
    "return": "returns",
    "unwind": "unwinds",
    "raise": "raises",
}
FLOW_KIND_CODES = {
    "call": "c",
    "resume": "r",
    "yield": "y",
    "return": "t",
    "unwind": "u",
    "raise": "e",
}
FLOW_NODE_KINDS = {
    "command": "command",
    "function": "function",
    "object": "object",
    "coroutine": "coroutine",
    "generator": "generator",
    "loop": "event loop",
}
FLOW_NODE_ICONS = {
    "command": "▶",
    "function": "ƒ",
    "object": "◉",
    "coroutine": "⟳",
    "generator": "↻",
    "loop": "∞",
}
FLOW_MAP_NODE_WIDTH = 40

# The short explanations are used both by the `V` chooser and the `?` guide.
# They are deliberately questions a programmer is likely to ask, not feature
# names, so the viewer teaches the workflow instead of just listing tabs.
VIEW_TITLES = {"os": "OS", "cstacks": "C stacks"}
VIEW_SUMMARIES = {
    "summary": "The whole story: result, time, concurrency, errors and next steps.",
    "tree": "What called what, nested, with total and self time for each call.",
    "steps": "The exact event order; inspect source, values, stack and locals.",
    "flow": "How control moved between objects, coroutines and tasks; M shows a flat architecture map.",
    "objects": "Who holds your objects and how each attribute changed.",
    "timeline": "When each task/thread ran, waited, and overlapped with others.",
    "profile": "Which functions spent the most self time; sort and drill in.",
    "source": "Which lines ran, how often, and where the time went.",
    "memory": "Where net Python allocations happened, by line.",
    "flame": "Sampled Python stack trees (sample or both recording mode).",
    "os": "Audit actions and imported syscalls: what touched the OS.",
    "cstacks": "Perf samples of native C stacks, including CPython internals.",
}
VIEW_SHORT_KEYS = {
    "summary": "j/k scroll",
    "tree": "j/k  h/l fold  Enter steps",
    "steps": "j/k step  o/u  n/N call  Enter steps  P replay",
    "flow": "j/k h/l or [ ] f n/N C e r u Enter P replay M map",
    "objects": "j/k  [ ] attribute  Enter Flow",
    "timeline": "j/k lane  h/l run  Enter steps",
    "profile": "j/k  s sort  Enter tree",
    "source": "j/k line  [ ] file  Enter steps",
    "memory": "j/k allocation  Enter source",
    "flame": "j/k frame",
    "os": "j/k event  Enter step",
    "cstacks": "j/k sample  Enter step",
}


# ================================================================ helpers


class _LocalSettings:
    """Suppression rules when the viewer runs without the recorder's settings."""

    _LOCATION = re.compile(r"(.+):(\d+)")

    def __init__(self) -> None:
        self.suppress: list[str] = []
        self.focus: list[str] = []
        self.watchpoints: list[str] = []
        self.tracepoints: list = []
        self.stop_conditions: list[str] = []
        self.mode = "events"
        self.memory = False
        self.include_libraries = False
        self.library_stubs = False
        self.audit = False
        self.audit_patterns = ()
        self.c_stacks = False
        self.perf_hz = 99
        self.session = None
        self.c_calls = self.lines = self.bytecode = False

    def add(self, pattern: str) -> None:
        if pattern.strip() and pattern.strip() not in self.suppress:
            self.suppress.append(pattern.strip())

    def remove(self, pattern: str) -> None:
        if pattern in self.suppress:
            self.suppress.remove(pattern)

    def focus_on(self, pattern: str) -> None:
        if pattern.strip() and pattern.strip() not in self.focus:
            self.focus.append(pattern.strip())

    def unfocus(self, pattern: str) -> None:
        if pattern in self.focus:
            self.focus.remove(pattern)

    def add_watch(self, expression: str) -> None:
        if expression.strip() and expression.strip() not in self.watchpoints:
            self.watchpoints.append(expression.strip())

    def remove_watch(self, expression: str) -> None:
        if expression in self.watchpoints:
            self.watchpoints.remove(expression)

    def tracepoint(self, pattern: str, condition: str = "", action: str = "mark"):
        class Point:
            def __init__(self, p, c, a):
                self.pattern, self.condition, self.action = p, c, a
        point = Point(pattern.strip(), condition.strip(), action)
        self.tracepoints.append(point)
        return point

    def remove_tracepoint(self, pattern: str) -> None:
        self.tracepoints = [t for t in self.tracepoints if t.pattern != pattern.strip()]

    def stop_when(self, condition: str) -> None:
        if condition.strip() and condition.strip() not in self.stop_conditions:
            self.stop_conditions.append(condition.strip())

    def clear_stop_conditions(self) -> None:
        self.stop_conditions.clear()

    def function_rule(self, qualname: str):
        for p in self.suppress:
            if not self._LOCATION.fullmatch(p) and fnmatch.fnmatchcase(qualname, p):
                return p
        return None

    def location_rule(self, filename: str, line):
        if not line:
            return None
        base = filename if filename.startswith("<") else os.path.basename(filename)
        for p in self.suppress:
            m = self._LOCATION.fullmatch(p)
            if m and int(m.group(2)) == line and (
                fnmatch.fnmatchcase(base, m.group(1)) or fnmatch.fnmatchcase(filename, m.group(1))
            ):
                return p
        return None



def is_command(node: Node) -> bool:
    """The top-level code of the typed command (a coroutine under --asyncio)."""
    return node.name == "<module>"


def real_loc(filename: str, line: int | None = None) -> str:
    """'<repl-3>:1' or 'module.py:12': the name Python itself reports."""
    base = filename if filename.startswith("<") else filename.rsplit("/", 1)[-1]
    return f"{base}:{line}" if line else base


def real_call(node: Node) -> str:
    if is_command(node) or node.name.endswith(("<genexpr>", "<listcomp>", "<dictcomp>", "<setcomp>")):
        return node.name
    return f"{node.name}({node.args})"


def fit(text: str, width: int) -> str:
    """Pad or cut `text` to exactly `width` columns."""
    if width <= 0:
        return ""
    if len(text) > width:
        return text[: max(width - 1, 0)] + "…"
    return text.ljust(width)


def bar(fraction: float, width: int) -> str:
    """A horizontal bar with 1/8-column resolution."""
    eighths = max(0, min(int(round(fraction * width * 8)), width * 8))
    full, part = divmod(eighths, 8)
    text = "█" * full + (EIGHTHS[part] if part else "")
    return text.ljust(width)


def plural(n: int, word: str, plural_word: str | None = None) -> str:
    return f"{n} {word if n == 1 else (plural_word or word + 's')}"


def percent(part: int, whole: int) -> str:
    return f"{100 * part / whole:.0f}%" if whole else "0%"


def _join(items: list[str]) -> str:
    if len(items) <= 1:
        return "".join(items)
    return ", ".join(items[:-1]) + " and " + items[-1]



def _header_lines(label: str) -> list[str]:
    """Split a lifeline name for a two-line header: "main · Task(tid=1)"."""
    if " \u00b7 " in label:
        return label.split(" \u00b7 ", 1)
    if len(label) > 14 and "(" in label:
        head, _, tail = label.partition("(")
        return [head, "(" + tail]
    return [label]


def _wrap(text: str, width: int, sep: str = " ") -> list[str]:
    """Wrap text at separators so each line fits `width`."""
    if width <= 0:
        return [text]
    parts = text.split(sep)
    lines: list[str] = []
    current = ""
    for k, part in enumerate(parts):
        piece = part if k == 0 else sep + part
        if current and len(current) + len(piece) > width:
            lines.append(current)
            current = part if k else piece
            if k:
                current = sep.lstrip() + part if sep.strip() else part
        else:
            current += piece
    if current:
        lines.append(current)
    return [line if len(line) <= width else line[: width - 1] + "…" for line in lines]


def _ensure_visible(cursor: int, top: int, height: int) -> int:
    """Return a scroll offset that keeps `cursor` on screen."""
    if height <= 0 or cursor < top:
        return cursor
    if cursor >= top + height:
        return cursor - height + 1
    return top


# ================================================================ analysis


@dataclass(slots=True)
class FunctionStats:
    name: str  # qualname, or a <placeholder> for idle time
    location: str  # real_loc of the definition
    plain: str  # wording for the Summary
    plain_location: str
    calls: int = 0
    self_ns: int = 0
    total_ns: int = 0
    nodes: list[int] = field(default_factory=list)
    pseudo: bool = False
    idle: bool = False


@dataclass(slots=True)
class Profile:
    functions: list[FunctionStats]
    node_self_ns: list[int]
    waiting_ns: int
    outside_ns: int


IDLE_NAME = "<idle: every task waiting>"
OUTSIDE_NAME = "<outside traced code>"


def build_profile(trace: Trace, command: str) -> Profile:
    """Self and total time per function and per call.

    Between two consecutive steps, the elapsed time goes to the function on
    top of the stack (self) and to each distinct function on the stack
    (total), so recursion is counted once. Time after the outermost
    coroutine suspends, until the next step, is idle time.
    """
    nodes = trace.nodes
    stats: dict[tuple[str, int, str], FunctionStats] = {}
    node_key: list[tuple[str, int, str]] = []
    for node in nodes:
        k = (node.filename, node.firstlineno, node.name)
        node_key.append(k)
        st = stats.get(k)
        if st is None:
            plain = command if is_command(node) else P.function_name(node.name, node.kind)
            st = stats[k] = FunctionStats(
                node.name,
                real_loc(node.filename, node.firstlineno),
                plain,
                P.place(node.filename, node.firstlineno),
            )
        st.calls += 1
        st.nodes.append(node.id)

    node_self = [0] * len(nodes)
    waiting = outside = 0
    events = trace.events
    # C calls: a C function's self time is the time its caller spends inside
    # it with no traced Python code running (coroutine.send's own work, not
    # the coroutine's). Its total is the whole call.
    c_stats: dict[str, FunctionStats] = {}
    open_c: dict[int, list[tuple[int, FunctionStats]]] = {}
    for i, e in enumerate(events):
        next_t = events[i + 1].t_ns if i + 1 < len(events) else e.t_ns
        dt = next_t - e.t_ns
        if e.kind == "ccall" and e.dur_ns is not None:
            name = e.value.split("  on ", 1)[0].split("(", 1)[0] + " [C]"
            cst = c_stats.get(name)
            if cst is None:
                cst = c_stats[name] = FunctionStats(name, "C", name, "C code")
            cst.calls += 1
            cst.total_ns += e.dur_ns
            open_c.setdefault(e.node, []).append((e.t_ns + e.dur_ns, cst))
        if e.kind in ("call", "resume", "raise", "ccall", "line", "op"):
            after = e.stack
        else:
            after = e.stack[:-1]
            if (
                e.kind == "yield"
                and nodes[e.node].is_async
                and not (len(e.stack) >= 2 and nodes[e.stack[-2]].is_async)
            ):
                waiting += dt
                continue
        if not after:
            outside += dt
            continue
        top = after[-1]
        pending = open_c.get(top)
        while pending and pending[-1][0] <= e.t_ns:
            pending.pop()
        if pending:
            pending[-1][1].self_ns += dt
        else:
            node_self[top] += dt
            stats[node_key[top]].self_ns += dt
        for k in {node_key[n] for n in after}:
            stats[k].total_ns += dt

    functions = list(stats.values()) + list(c_stats.values())
    if waiting:
        functions.append(FunctionStats(IDLE_NAME, "", "waiting: nothing to run", "",
                                       0, waiting, waiting, pseudo=True, idle=True))
    if outside:
        functions.append(FunctionStats(OUTSIDE_NAME, "", "outside traced code", "",
                                       0, outside, outside, pseudo=True))
    return Profile(functions, node_self, waiting, outside)


@dataclass(slots=True)
class Run:
    start_ns: int
    end_ns: int
    first_event: int
    last_event: int
    waits_on: str  # repr of what it suspended on at the end, "" if it didn't


@dataclass(slots=True)
class Lane:
    task: str  # real task name, "" outside any task
    coroutine: str  # qualname of the task's first traced frame
    plain: str = ""  # wording for the Summary
    runs: list[Run] = field(default_factory=list)
    thread: str = ""  # thread that ran this task (multi-thread recordings)

    @property
    def start_ns(self) -> int:
        return self.runs[0].start_ns

    @property
    def end_ns(self) -> int:
        return self.runs[-1].end_ns

    @property
    def running_ns(self) -> int:
        return sum(r.end_ns - r.start_ns for r in self.runs)


_AUTO_TASK = re.compile(r"Task-\d+")


def build_timeline(trace: Trace, command: str) -> list[Lane]:
    """One lane per asyncio task, plus one for code outside any task.

    A run is a stretch of consecutive steps from one task: the task had the
    event loop then. The gaps between runs are waits.
    """
    lanes: dict[tuple[str, str], Lane] = {}
    previous = None
    for i, e in enumerate(trace.events):
        task = e.task or ""
        key = (task, e.thread or "")
        lane = lanes.get(key)
        if lane is None:
            lane = lanes[key] = Lane(task, trace.nodes[e.node].name, thread=e.thread or "")
        if key == previous and lane.runs:
            run = lane.runs[-1]
            run.end_ns = e.t_ns
            run.last_event = i
        else:
            lane.runs.append(Run(e.t_ns, e.t_ns, i, i, ""))
        lane.runs[-1].waits_on = e.value if e.kind == "yield" else ""
        previous = key

    for lane in lanes.values():
        if not lane.task:
            lane.plain = "outside any task"
        elif lane.coroutine == "<module>":
            lane.plain = command
        elif _AUTO_TASK.fullmatch(lane.task):
            lane.plain = f"{P.function_name(lane.coroutine)} ({lane.task})"
        else:
            lane.plain = lane.task
    return list(lanes.values())


@dataclass(slots=True)
class WaitEdge:
    source: str
    target: str
    wait_ns: int
    snapshots: int


@dataclass(slots=True)
class Causality:
    edges: list[WaitEdge]
    chain: list[str]
    chain_ns: int


def build_causality(trace: Trace) -> Causality:
    """Which asyncio task waited for which, from the task snapshots.

    TaskState.waiting_on_task is filled by the recorder when it can see that
    a task is awaiting another Task object.  Between snapshots the same wait
    is charged to the edge until it disappears, which gives a useful duration
    without requiring an event per millisecond.  The longest chain in that
    wait-for graph is reported as an observed critical chain; it is a chain of
    waiting, not a claim about CPU scheduling.
    """
    events = trace.events
    edges: dict[tuple[str, str], list[int]] = {}
    snapshot_at = [i for i, e in enumerate(events) if e.tasks]
    for k, i in enumerate(snapshot_at):
        next_i = snapshot_at[k + 1] if k + 1 < len(snapshot_at) else len(events) - 1
        if next_i <= i:
            next_i = i + 1
        dt = max(events[min(next_i, len(events) - 1)].t_ns - events[i].t_ns, 0)
        seen = set()
        for state in events[i].tasks or ():
            target = getattr(state, "waiting_on_task", "")
            if state.name and target and state.name != target:
                key = (state.name, target)
                if key in seen:
                    continue
                seen.add(key)
                item = edges.setdefault(key, [0, 0])
                item[0] += dt
                item[1] += 1
    wait_edges = [WaitEdge(a, b, vals[0], vals[1]) for (a, b), vals in edges.items()]
    wait_edges.sort(key=lambda e: e.wait_ns, reverse=True)

    graph: dict[str, list[WaitEdge]] = {}
    for edge in wait_edges:
        graph.setdefault(edge.source, []).append(edge)
    best: list[str] = []
    best_ns = 0
    visiting: set[str] = set()

    def walk(task: str, chain: list[str], total: int) -> None:
        nonlocal best, best_ns
        if total > best_ns:
            best, best_ns = chain[:], total
        if task in visiting:
            return
        visiting.add(task)
        for edge in graph.get(task, ()):
            if edge.target in chain:
                continue
            chain.append(edge.target)
            walk(edge.target, chain, total + edge.wait_ns)
            chain.pop()
        visiting.discard(task)

    for task in sorted(graph):
        walk(task, [task], 0)
    return Causality(wait_edges, best, best_ns)


@dataclass(slots=True)
class ThreadWait:
    """A blocking call whose interval overlaps work on other threads."""

    waiter: str
    function: str
    start_ns: int
    end_ns: int
    threads: tuple[str, ...]
    events: int


_BLOCKING_NAMES = ("acquire", "wait", "join", "recv", "accept", "sleep", "get")


def _looks_blocking(name: str) -> bool:
    low = name.lower()
    return any(word in low for word in _BLOCKING_NAMES)


def build_thread_waits(trace: Trace) -> list[ThreadWait]:
    """Find blocking C calls or library stubs that span another thread's work.

    This is an observation from timestamps, not lock instrumentation: a long
    ``lock.acquire`` with events from another thread inside its interval is
    shown as "this thread was blocked while that thread ran".  Recording C
    calls (and library stubs/focus when the blocking call lives in a library)
    makes this richer.
    """
    events = trace.events
    if len({e.thread for e in events if e.thread}) < 2:
        return []
    waits: list[ThreadWait] = []
    for e in events:
        if e.kind != "ccall" or e.dur_ns is None or e.dur_ns <= 200_000:
            continue
        name = e.value.split("  on ", 1)[0].split("(", 1)[0].strip()
        if not _looks_blocking(name):
            continue
        other = [
            x for x in events
            if x.thread != e.thread and e.t_ns <= x.t_ns <= e.t_ns + e.dur_ns
        ]
        if other:
            waits.append(ThreadWait(
                e.thread, name, e.t_ns, e.t_ns + e.dur_ns,
                tuple(sorted({x.thread for x in other if x.thread})), len(other),
            ))
    for node in trace.nodes:
        if not getattr(node, "stub", False) or node.end_ns is None or node.duration_ns <= 200_000:
            continue
        if not _looks_blocking(node.name):
            continue
        other = [
            x for x in events
            if x.thread != node.thread and node.start_ns <= x.t_ns <= node.end_ns
        ]
        if other:
            waits.append(ThreadWait(
                node.thread, node.name, node.start_ns, node.end_ns,
                tuple(sorted({x.thread for x in other if x.thread})), len(other),
            ))
    waits.sort(key=lambda w: w.end_ns - w.start_ns, reverse=True)
    return waits


@dataclass(slots=True)
class ErrorStory:
    origin: int  # node where the exception was first raised
    caught_by: int | None  # node that handled it, None if it escaped
    reached: int  # outermost node it propagated out of


def build_errors(trace: Trace) -> list[ErrorStory]:
    nodes = trace.nodes
    stories = []
    for node in nodes:
        if node.exception is None:
            continue
        # The origin is the deepest call that failed with this exception.
        if any(nodes[c].exception == node.exception for c in node.children):
            continue
        top = node
        while top.parent is not None and nodes[top.parent].exception == node.exception:
            top = nodes[top.parent]
        stories.append(ErrorStory(node.id, top.parent, top.id))
    return stories



# ------------------------------------------------------------------- flow

PROMPT_ID, LOOP_ID = -1, -2  # pseudo participants
SUSPENDABLE = ("coroutine", "generator", "async generator")
_INTERNAL_LABEL = re.compile(r"\b[A-Za-z_][\w.<>]*#\d+\b")
_IDENT_ATTRS = ("name", "id", "tid", "key", "label", "ident", "pid", "index", "number")


class Names:
    """Readable names for everything the recorder labelled internally.

    One instance of a type is just its type (Kernel). Several are told apart
    by an identifying attribute (Task(tid=1)), else by order (Task 2).
    Tasks are named after their coroutine and the object holding it
    ("main · Task(tid=1)"), or their asyncio task name.
    """

    def __init__(self, trace: Trace, states: "ObjectStates", command: str) -> None:
        self.trace, self.states, self.command = trace, states, command
        parts = trace.participants
        self.display: dict[int, str] = {}
        by_type: dict[str, list[int]] = {}
        coros: dict[str, list[int]] = {}
        for p in parts:
            if p.kind == "object":
                by_type.setdefault(p.type_name, []).append(p.id)
            elif p.kind in SUSPENDABLE:
                coros.setdefault(p.label.rsplit("#", 1)[0].rsplit(".", 1)[-1], []).append(p.id)
            elif p.kind == "command":
                self.display[p.id] = command
            else:
                self.display[p.id] = p.label
        for type_name, pids in by_type.items():
            if len(pids) == 1:
                self.display[pids[0]] = type_name
                continue
            named = self._by_attribute(type_name, pids)
            for k, pid in enumerate(pids, 1):
                self.display[pid] = named.get(pid, f"{type_name} {k}")
        for base, pids in coros.items():
            for k, pid in enumerate(pids, 1):
                self.display[pid] = base if len(pids) == 1 else f"{base} {k}"
        self._by_label = {p.label: self.display[p.id] for p in parts}
        self._holders: dict[int, str] = {}
        self._taken: set[int] = set()

    def _first_value(self, pid: int, attr: str) -> str | None:
        value = self.trace.participants[pid].initial.get(attr)
        if value not in (None, "None"):
            return value
        for c in self.states.by_part.get(pid, ()):
            if c.attr == attr and c.new not in (None, "None"):
                return c.new
        return None

    def _by_attribute(self, type_name: str, pids: list[int]) -> dict[int, str]:
        for attr in _IDENT_ATTRS:
            values = [self._first_value(pid, attr) for pid in pids]
            if all(v is not None and len(v) <= 16 for v in values) and len(set(values)) == len(values):
                return {pid: f"{type_name}({attr}={v})" for pid, v in zip(pids, values)}
        return {}

    def task(self, pid: int) -> str:
        """Name for a task lifeline: its coroutine plus what holds it.

        "main · Task(tid=1)" when one of your objects holds the coroutine
        (matched in order of appearance), "fetch · fetch-1" for a named
        asyncio task, else just the coroutine.
        """
        if pid < 0:
            return self(pid)
        if pid in self._holders:
            return self._holders[pid]
        t = self.trace
        p = t.participants[pid]
        short = p.label.rsplit("#", 1)[0].rsplit(".", 1)[-1]
        label = self(pid)
        if p.kind in SUSPENDABLE:
            qual = p.label.rsplit("#", 1)[0]
            wanted = (f"<coroutine {qual}>", f"<generator {qual}>", p.label)
            for obj in t.participants:
                if obj.kind != "object" or obj.id in self._taken:
                    continue
                values = list(obj.initial.values()) + [c.new for c in self.states.by_part.get(obj.id, ())]
                if any(v in wanted for v in values):
                    self._taken.add(obj.id)
                    label = f"{short} \u00b7 {self(obj.id)}"
                    break
            else:
                first = t.events[p.first_event] if p.first_event < len(t.events) else None
                task = t.nodes[first.node].task if first is not None else None
                if task and not re.fullmatch(r"Task-\d+", task):
                    label = f"{short} \u00b7 {task}"
        self._holders[pid] = label
        return label

    def __call__(self, pid: int) -> str:
        if pid == PROMPT_ID:
            return "prompt"
        if pid == LOOP_ID:
            return "event loop"
        return self.display.get(pid, "?")

    def rename(self, text: str) -> str:
        """Replace internal labels (Task#2) in a value with readable names."""
        if "#" not in text:
            return text
        return _INTERNAL_LABEL.sub(lambda m: self._by_label.get(m.group(0), m.group(0)), text)


@dataclass(slots=True)
class FlowLane:
    """One lifeline in the Flow view."""

    pid: int  # participant id, LOOP_ID for asyncio's loop
    label: str
    kind: str
    first: int
    last: int
    note: str = ""  # a short description shown in the state pane


@dataclass(slots=True)
class FlowRow:
    """How one step is drawn in the Flow view."""

    event: int
    src: int  # lane index; -1 means "from outside" (the prompt)
    dst: int
    kind: str
    label: str
    dashed: bool  # control going back: return, yield, raise out
    internal: bool  # happens within one lifeline: drawn as a dot
    depth: int  # nesting within its lifeline, for indenting internal rows
    folded: bool  # hidden unless folded rows are shown (r)
    turn: str = ""  # text of the turn separator drawn above this row
    library: bool = False  # a library-stub row (hidden by default in Flow)


@dataclass(slots=True)
class FlowMapEdge:
    """Aggregated interactions between two Flow components."""

    a: int
    b: int
    a_to_b: dict[str, int]
    b_to_a: dict[str, int]

    @property
    def total(self) -> int:
        return sum(self.a_to_b.values()) + sum(self.b_to_a.values())

    def counts_to(self, src: int, dst: int) -> dict[str, int]:
        if src == self.a and dst == self.b:
            return self.a_to_b
        if src == self.b and dst == self.a:
            return self.b_to_a
        return {}


@dataclass(slots=True)
class FlowMap:
    """Flat component/interaction graph derived from the visible Flow rows."""

    nodes: list[int]
    edges: list[FlowMapEdge]
    tree: list[FlowMapEdge]
    cross: list[FlowMapEdge]
    roots: list[int]
    children: dict[int, list[int]]
    inside: dict[int, int]
    outgoing: dict[int, int]
    incoming: dict[int, int]
    total: int


def build_flow(trace: Trace, names: Names, collapse: bool,
               show_library: bool = True, hidden_events=None) -> tuple[list[FlowLane], list[FlowRow]]:
    """Lay each step out as a row between lifelines.

    With collapse on, every coroutine in an await chain shares the lifeline
    of the task it belongs to: a trap yielded through `trap`, `spawn` and
    `main` is one arrow from that task to whatever drives it. Each time a
    driver (your kernel, or asyncio's loop) starts or resumes a task, a turn
    separator is drawn.

    show_library controls whether library-stub calls get their own lifelines
    and rows; the viewer keeps them off by default because they explode the
    diagram. Rows stay aligned with event indices either way. ``hidden_events``
    marks events suppressed in the current view; those rows stay as placeholders
    so indices remain aligned, but they do not create lifelines.
    """
    nodes, events, parts = trace.nodes, trace.events, trace.participants

    root_cache: dict[int, int] = {}

    def root(nid: int) -> int:
        """Outermost coroutine of the await chain this frame belongs to."""
        r = root_cache.get(nid)
        if r is None:
            n = nodes[nid]
            while (
                n.parent is not None
                and nodes[n.parent].kind in SUSPENDABLE
                and n.kind in SUSPENDABLE
                and not events[n.first_event].via
            ):
                n = nodes[n.parent]
            r = root_cache[nid] = n.id
        return r

    def lane_pid(nid: int) -> int:
        node = nodes[nid]
        if collapse and node.kind in SUSPENDABLE and parts[node.owner].kind in SUSPENDABLE:
            return nodes[root(nid)].owner
        return node.owner

    lanes: list[FlowLane] = []
    lane_of: dict[int, int] = {}

    def lane(pid: int, step: int) -> int:
        index = lane_of.get(pid)
        if index is None:
            index = lane_of[pid] = len(lanes)
            kind = "loop" if pid == LOOP_ID else parts[pid].kind
            label = names.task(pid) if collapse and kind in SUSPENDABLE else names(pid)
            lanes.append(FlowLane(pid, label, kind, step, step))
        fl = lanes[index]
        fl.last = max(fl.last, step)
        return index

    def is_root_driven(i: int) -> bool:
        e = events[i]
        node = nodes[e.node]
        return node.kind in SUSPENDABLE and root(e.node) == e.node

    rows: list[FlowRow] = []
    for i, e in enumerate(events):
        if hidden_events is not None and hidden_events[i]:
            # Keep one placeholder row per event so indices stay aligned, but
            # do not create a lifeline for suppressed calls/participants.
            rows.append(FlowRow(i, -1, -1, e.kind, "", True, True, 0, False))
            continue
        node = nodes[e.node]
        kind = e.kind
        if node.stub and not show_library:
            # A placeholder keeps event-index alignment without creating a
            # lifeline (or a row) for library call/return stubs.
            rows.append(FlowRow(i, -1, -1, kind, "", True, True, 0, True,
                                library=True))
            continue
        me = lane(lane_pid(e.node), i)
        method = node.name.rsplit(".", 1)[-1]
        same_lane_frames = sum(1 for n in e.stack if lane_of.get(lane_pid(n)) == me)
        depth = max(same_lane_frames - 1, 0)
        value = names.rename(e.value)

        if len(e.stack) >= 2 and not (e.via and node.kind in SUSPENDABLE):
            peer = lane(lane_pid(e.stack[-2]), i)
        elif node.name == "<module>":
            peer = -1  # the prompt, drawn as an arrow from the left edge
        else:
            peer = lane(LOOP_ID, i)

        if kind in ("ccall", "line", "op"):
            if kind == "ccall":
                dur = f"  [{duration(e.dur_ns)}]" if e.dur_ns is not None else ""
                label = f"C {value}{dur}"
            elif kind == "line":
                label = f"line {e.lines[-1] if e.lines else '?'}: {e.value}"
            else:
                label = f"{e.offset:>4} {e.value}"
            for pid in e.changed:
                lane(pid, i)
            rows.append(FlowRow(i, me, me, kind, label, False, True, depth, False))
            continue

        internal = peer == me
        is_init = method == "__init__" and parts[node.owner].kind == "object"
        echo = collapse and node.kind in SUSPENDABLE and not is_root_driven(i)
        turn = ""
        folded = False

        if kind == "call":
            if is_init:
                label = f"create {names(node.owner)}" + (f"  with {value}" if value else "")
            elif node.name == "<module>":
                label = f"run {names(node.owner)}"
            elif node.kind in SUSPENDABLE and internal:
                label = f"await {method}({value})"
            else:
                label = f"{method}({value})"
            if node.is_async and not internal and peer != -1 and root(e.node) == e.node:
                turn = f"{lanes[peer].label} starts {lanes[me].label}"
            row = FlowRow(i, peer, me, kind, label, False, internal, depth, False, turn)
        elif kind == "return":
            folded = is_init or (value == "None" and node.kind not in SUSPENDABLE)
            label = f"{method} returned {value}" if internal else f"return {value}"
            if node.name == "<module>":
                label = f"finished: {value}"
            row = FlowRow(i, me, peer, kind, label, True, internal, depth, folded)
        elif kind == "yield":
            if echo:
                row = FlowRow(i, me, me, kind, f"{method} passes {value} up", True, True, depth, True)
            else:
                chain = [nodes[n].name.rsplit(".", 1)[-1] for n in _yield_chain(events, i)]
                via = f"   from {' > '.join(chain)}" if collapse and len(chain) > 1 else ""
                label = f"yield {value}{via}"
                row = FlowRow(i, me, peer, kind, label, True, internal, depth, False)
        elif kind == "resume":
            if echo:
                row = FlowRow(i, me, me, kind, f"{method} continues", False, True, depth, True)
            else:
                if not internal and node.is_async:
                    turn = f"{lanes[peer].label} resumes {lanes[me].label}"
                row = FlowRow(i, peer, me, kind, "resume", False, internal, depth, False, turn)
        elif kind == "unwind":
            row = FlowRow(i, me, peer, kind, f"raise {value}", True, internal, depth, False)
        else:  # raise
            if e.origin is not None:
                label = f"{method} receives {value.split(':')[0]} from {nodes[e.origin].name.rsplit('.', 1)[-1]}"
            else:
                label = f"{method} raises {value}"
            row = FlowRow(i, me, me, kind, label, False, True, depth, False)
        for pid in e.changed:
            lane(pid, i)
        row.library = node.stub
        rows.append(row)
    return lanes, rows


def build_flow_map(lanes: list[FlowLane], rows: list[FlowRow],
                   visible_ids) -> FlowMap:
    """Collapse visible Flow rows into a flat component interaction graph.

    Components are Flow lifelines. Rows that cross between lifelines become
    directed interaction counts by kind; internal rows contribute to the
    component's "inside" count. A maximum spanning tree supplies the map
    branches and leftover pairs are returned as cross-links, so cycles do not
    disappear from the overview.
    """
    nodes: set[int] = set()
    inside: dict[int, int] = {}
    outgoing: dict[int, int] = {}
    incoming: dict[int, int] = {}
    directed: dict[tuple[int, int], dict[str, int]] = {}

    for event_index in visible_ids:
        row = rows[event_index]
        if row.src >= 0:
            nodes.add(row.src)
        if row.dst >= 0:
            nodes.add(row.dst)
        if row.src < 0 or row.dst < 0:
            continue
        if row.internal or row.src == row.dst:
            inside[row.src] = inside.get(row.src, 0) + 1
            continue
        counts = directed.setdefault((row.src, row.dst), {})
        counts[row.kind] = counts.get(row.kind, 0) + 1
        outgoing[row.src] = outgoing.get(row.src, 0) + 1
        incoming[row.dst] = incoming.get(row.dst, 0) + 1

    edges_by_pair: dict[tuple[int, int], FlowMapEdge] = {}
    for (src, dst), counts in directed.items():
        if src == dst:
            continue
        a, b = (src, dst) if src < dst else (dst, src)
        edge = edges_by_pair.get((a, b))
        if edge is None:
            edge = FlowMapEdge(a, b, {}, {})
            edges_by_pair[(a, b)] = edge
        target = edge.a_to_b if src == a else edge.b_to_a
        for kind, count in counts.items():
            target[kind] = target.get(kind, 0) + count
    edges = list(edges_by_pair.values())

    parent = {node: node for node in nodes}

    def find(node: int) -> int:
        while parent[node] != node:
            parent[node] = parent[parent[node]]
            node = parent[node]
        return node

    def union(a: int, b: int) -> bool:
        root_a, root_b = find(a), find(b)
        if root_a == root_b:
            return False
        parent[root_b] = root_a
        return True

    tree: list[FlowMapEdge] = []
    cross: list[FlowMapEdge] = []
    for edge in sorted(edges, key=lambda item: (-item.total, item.a, item.b)):
        if union(edge.a, edge.b):
            tree.append(edge)
        else:
            cross.append(edge)

    adjacency: dict[int, list[int]] = {node: [] for node in nodes}
    edge_lookup: dict[tuple[int, int], FlowMapEdge] = {}
    for edge in tree:
        adjacency[edge.a].append(edge.b)
        adjacency[edge.b].append(edge.a)
        edge_lookup[(edge.a, edge.b)] = edge
        edge_lookup[(edge.b, edge.a)] = edge

    weights: dict[int, int] = {}
    for edge in edges:
        weights[edge.a] = weights.get(edge.a, 0) + edge.total
        weights[edge.b] = weights.get(edge.b, 0) + edge.total

    roots: list[int] = []
    seen: set[int] = set()
    for start in sorted(nodes):
        if start in seen:
            continue
        component: list[int] = []
        stack = [start]
        seen.add(start)
        while stack:
            node = stack.pop()
            component.append(node)
            for neighbor in adjacency[node]:
                if neighbor not in seen:
                    seen.add(neighbor)
                    stack.append(neighbor)
        commands = [node for node in component if lanes[node].kind == "command"]
        if commands:
            root = min(commands, key=lambda node: lanes[node].first)
        else:
            root = max(
                component,
                key=lambda node: (weights.get(node, 0), -lanes[node].first),
            )
        roots.append(root)
    roots.sort(key=lambda node: (0 if lanes[node].kind == "command" else 1,
                                 lanes[node].first))

    children: dict[int, list[int]] = {node: [] for node in nodes}
    for root in roots:
        parent_node = {root: None}
        order = [root]
        for node in order:
            for neighbor in adjacency[node]:
                if neighbor in parent_node:
                    continue
                parent_node[neighbor] = node
                children[node].append(neighbor)
                order.append(neighbor)
        for node in order:
            children[node].sort(key=lambda child: (
                -edge_lookup[(node, child)].total,
                lanes[child].first,
                lanes[child].label,
            ))

    return FlowMap(
        nodes=sorted(nodes),
        edges=edges,
        tree=tree,
        cross=cross,
        roots=roots,
        children=children,
        inside=inside,
        outgoing=outgoing,
        incoming=incoming,
        total=sum(edge.total for edge in edges),
    )


def format_flow_counts(counts: dict[str, int], compact: bool = False) -> str:
    """Format interaction counts.

    Full labels read "3 calls · 2 resumes"; compact labels use the single-letter
    codes from FLOW_KIND_CODES (for example "3c 2r") so the map stays narrow.
    """
    parts: list[str] = []
    for kind in FLOW_KIND_ORDER:
        count = counts.get(kind, 0)
        if not count:
            continue
        if compact:
            code = FLOW_KIND_CODES.get(kind, kind[:1])
            parts.append(f"{count}{code}")
        else:
            word = kind if count == 1 else FLOW_KIND_PLURALS.get(kind, kind + "s")
            parts.append(f"{count} {word}")
    for kind in sorted(counts):
        if kind in FLOW_KIND_ORDER:
            continue
        count = counts[kind]
        if compact:
            parts.append(f"{count}{kind[:1]}")
        else:
            word = kind if count == 1 else kind + "s"
            parts.append(f"{count} {word}")
    return " ".join(parts) if compact else " · ".join(parts)


def _clip_map_text(text: str, width: int) -> str:
    if width <= 0:
        return ""
    if len(text) <= width:
        return text
    if width == 1:
        return "…"
    return text[:width - 1] + "…"


def _plain_state_value(value: str) -> str:
    """Drop quotes around a simple string state value."""
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
        inner = value[1:-1]
        if "\\" not in inner:
            return inner
    return value


def _map_edge_label(edge: FlowMapEdge, parent: int, child: int) -> str:
    parts: list[str] = []
    down = edge.counts_to(parent, child)
    up = edge.counts_to(child, parent)
    if down:
        parts.append("→ " + format_flow_counts(down, compact=True))
    if up:
        parts.append("← " + format_flow_counts(up, compact=True))
    return "  ".join(parts)


def _slice_styled_text(parts: StyleAndTextTuples, start: int,
                       width: int) -> StyleAndTextTuples:
    if width <= 0:
        return []
    out: StyleAndTextTuples = []
    pos = 0
    for style, text in parts:
        end = pos + len(text)
        if end <= start:
            pos = end
            continue
        if pos >= start + width:
            break
        low = max(start - pos, 0)
        high = min(end - start, width)
        if high > low:
            out.append((style, text[low:high]))
        pos = end
    return out


def render_flow_map(flow_map: FlowMap, lanes: list[FlowLane],
                    width: int, states: dict[int, str] | None = None,
                    state_note: str = "") -> list[StyleAndTextTuples]:
    """Render the component graph as a left-to-right architecture map."""
    width = max(width, 1)
    state_lines = states or {}
    icon_legend = " ".join(
        f"{FLOW_NODE_ICONS[kind]} {FLOW_NODE_KINDS.get(kind, kind)}"
        for kind in FLOW_NODE_ICONS
    )
    direction = " → parent to child   ← child to parent"
    if state_note:
        direction += f"   {state_note}"
    lines: list[StyleAndTextTuples] = [
        [("class:title", " Flow map"),
         ("class:dim", _clip_map_text(
             f"   {len(flow_map.nodes)} components · {len(flow_map.edges)} links · "
             f"{flow_map.total} interactions", max(width - 9, 0)))],
        [("class:dim", _clip_map_text(direction, width))],
        [("class:dim", _clip_map_text(
            " labels: c=call  r=resume  y=yield  t=return  u=unwind  e=raise", width))],
        [("class:dim", _clip_map_text(" " + icon_legend, width))],
        [],
    ]
    if not flow_map.nodes:
        lines.append([("class:dim", " No visible components at this position.")])
        return lines

    raw_labels = {
        node: lanes[node].label.replace("\n", " ") for node in flow_map.nodes
    }
    tile_widths = {
        node: min(FLOW_MAP_NODE_WIDTH, len(raw_labels[node]) + 4)
        for node in flow_map.nodes
    }
    for node in flow_map.nodes:
        state_text = state_lines.get(node)
        if state_text:
            tile_widths[node] = max(
                tile_widths[node],
                min(FLOW_MAP_NODE_WIDTH, len(state_text) + 2),
            )

    depth: dict[int, int] = {}
    for root in flow_map.roots:
        depth[root] = 0
        stack = [root]
        while stack:
            node = stack.pop()
            for child in flow_map.children.get(node, ()):
                depth[child] = depth.get(node, 0) + 1
                stack.append(child)
    for node in flow_map.nodes:
        depth.setdefault(node, 0)

    column_width: dict[int, int] = {}
    for node in flow_map.nodes:
        level = depth[node]
        column_width[level] = max(column_width.get(level, 0), tile_widths[node])

    tree_lookup: dict[tuple[int, int], FlowMapEdge] = {}
    for edge in flow_map.tree:
        tree_lookup[(edge.a, edge.b)] = edge
        tree_lookup[(edge.b, edge.a)] = edge

    edge_widths: list[int] = []
    for parent in flow_map.nodes:
        for child in flow_map.children.get(parent, ()):
            label = _map_edge_label(tree_lookup[(parent, child)], parent, child)
            edge_widths.append(len(label))
    gap = max(8, max(edge_widths, default=0) + 4)

    column_x: dict[int, int] = {}
    cursor_x = 0
    for level in sorted(column_width):
        column_x[level] = cursor_x
        cursor_x += column_width[level] + gap
    diagram_width = cursor_x - gap

    positions: dict[int, int] = {}
    next_y = 0

    def place(node: int) -> int:
        nonlocal next_y
        children = flow_map.children.get(node, ())
        if not children:
            y = next_y
            positions[node] = y
            next_y += 2
            return y
        y = place(children[0])
        for child in children[1:]:
            place(child)
        positions[node] = y
        return y

    for root in flow_map.roots:
        place(root)
    height = max(
        positions[node] + (2 if state_lines.get(node) else 1)
        for node in flow_map.nodes
    )

    canvas: list[list[tuple[str, str]]] = [
        [(" ", "") for _ in range(diagram_width)] for _ in range(height)
    ]

    def put(y: int, x: int, text: str, style: str = "") -> None:
        if not (0 <= y < height):
            return
        for offset, char in enumerate(text):
            cell = x + offset
            if 0 <= cell < diagram_width:
                canvas[y][cell] = (char, style)

    def put_parts(y: int, x: int, parts: StyleAndTextTuples) -> None:
        for style, text in parts:
            put(y, x, text, style)
            x += len(text)

    line_style = "class:map.line"
    label_style = "class:map.label"
    arrow_style = "class:mark"
    for parent in flow_map.nodes:
        children = flow_map.children.get(parent, ())
        if not children:
            continue
        py = positions[parent]
        px = column_x[depth[parent]]
        pw = column_width[depth[parent]]
        parent_right = px + pw - 1
        if len(children) == 1:
            child = children[0]
            child_x = column_x[depth[child]]
            arrow_x = child_x - 1
            line_start = parent_right + 1
            if arrow_x > line_start:
                put(py, line_start, "─" * (arrow_x - line_start), line_style)
            label = _map_edge_label(tree_lookup[(parent, child)], parent, child)
            if label:
                put(py, parent_right + 2, label, label_style)
            put(py, arrow_x, "▶", arrow_style)
            continue
        trunk_x = parent_right + 2
        put(py, parent_right + 1, "─", line_style)
        last_y = max(positions[child] for child in children)
        for y in range(py, last_y + 1):
            put(y, trunk_x, "│", line_style)
        for index, child in enumerate(children):
            cy = positions[child]
            if index == 0:
                corner = "┬"
            elif index == len(children) - 1:
                corner = "└"
            else:
                corner = "├"
            put(cy, trunk_x, corner, line_style)
            child_x = column_x[depth[child]]
            arrow_x = child_x - 1
            branch_start = trunk_x + 1
            if arrow_x > branch_start:
                put(cy, branch_start, "─" * (arrow_x - branch_start), line_style)
            label = _map_edge_label(tree_lookup[(parent, child)], parent, child)
            if label:
                put(cy, trunk_x + 2, label, label_style)
            put(cy, arrow_x, "▶", arrow_style)

    for node in flow_map.nodes:
        level = depth[node]
        width_here = column_width[level]
        label_width = max(width_here - 4, 0)
        label_text = _clip_map_text(raw_labels[node], label_width)
        pad = max(label_width - len(label_text), 0)
        lane = lanes[node]
        icon = FLOW_NODE_ICONS.get(lane.kind, "•")
        icon_style = (f"class:map.{lane.kind}"
                      if lane.kind in FLOW_NODE_ICONS else "class:name")
        put_parts(positions[node], column_x[level], [
            ("class:dim", "["),
            (icon_style, icon),
            ("class:dim", " "),
            ("class:name", label_text),
            ("class:dim", " " * pad + "]"),
        ])
        state_text = state_lines.get(node)
        if state_text:
            state_width = max(column_width[level] - 2, 0)
            put(
                positions[node] + 1,
                column_x[level] + 2,
                _clip_map_text(state_text.replace("\n", " "), state_width),
                "class:map.state",
            )

    for row in canvas:
        end = len(row)
        while end and row[end - 1][0] == " ":
            end -= 1
        if not end:
            lines.append([])
            continue
        fragments: StyleAndTextTuples = []
        for char, style in row[:end]:
            if fragments and fragments[-1][0] == style:
                fragments[-1] = (style, fragments[-1][1] + char)
            else:
                fragments.append((style, char))
        lines.append(fragments)

    if flow_map.cross:
        lines.append([])
        lines.append([("class:title", " Cross-links")])
        cross_width = max(diagram_width, width)
        for edge in flow_map.cross:
            pair = f"  {lanes[edge.a].label}  ↔  {lanes[edge.b].label}"
            lines.append([("class:name", _clip_map_text(pair, cross_width))])
            label = _map_edge_label(edge, edge.a, edge.b)
            if label:
                lines.append([("class:map.label",
                               _clip_map_text("      " + label, cross_width))])
    return lines


def rename_trace(trace: Trace, names: Names) -> None:
    """Rewrite internal labels (Task#2) in a trace's values.

    Viewers and exporters call this on a copy, so it is intentionally not
    cached by object id (ids can be reused after a trace is garbage
    collected).
    """
    r = names.rename
    for n in trace.nodes:
        n.args = r(n.args)
        if n.result is not None:
            n.result = r(n.result)
        if n.exception is not None:
            n.exception = r(n.exception)
    for e in trace.events:
        e.value = r(e.value)
        if e.locals:
            e.locals = tuple((k, r(v)) for k, v in e.locals)
        if e.tasks:
            e.tasks = tuple(
                type(st)(st.name, st.state, st.coroutines, r(st.waiting_on),
                         getattr(st, "waiting_on_task", ""))
                for st in e.tasks
            )
    for p in trace.participants:
        p.initial = {k: r(v) for k, v in p.initial.items()}
    trace.changes[:] = [
        type(c)(c.event, c.participant, c.attr,
                None if c.old is None else r(c.old), None if c.new is None else r(c.new), c.during, c.line)
        for c in trace.changes
    ]


def _yield_chain(events, i: int) -> list[int]:
    """For the outermost yield of a chain, the frames from it to the innermost."""
    e = events[i]
    j = i
    while (
        j > 0
        and events[j - 1].kind == "yield"
        and len(events[j - 1].stack) > len(events[j].stack)
        and events[j - 1].stack[: len(events[j].stack)] == events[j].stack
    ):
        j -= 1
    return list(events[j].stack[len(e.stack) - 1 :])


class ObjectStates:
    """Attribute values of tracked objects at any step, from recorded changes."""

    def __init__(self, trace: Trace) -> None:
        self.trace = trace
        self.by_part: dict[int, list] = {}
        for c in trace.changes:
            self.by_part.setdefault(c.participant, []).append(c)

    def state_at(self, pid: int, step: int) -> dict[str, str] | None:
        """Attributes after `step`, or None if the object wasn't seen yet."""
        p = self.trace.participants[pid]
        if step < p.first_event:
            return None
        state = dict(p.initial)
        for c in self.by_part.get(pid, ()):
            if c.event > step:
                break
            if c.new is None:
                state.pop(c.attr, None)
            else:
                state[c.attr] = c.new
        return state

    def changes_at(self, pid: int, step: int) -> dict[str, object]:
        return {c.attr: c for c in self.by_part.get(pid, ()) if c.event == step}



# ================================================================== viewer


class TraceViewer:
    def __init__(self, trace: Trace, settings=None, input=None, output=None,
                 exception=None, history=None, history_index=None,
                 start_event: int | None = None, jump_to_exception: bool = False,
                 jump_name: str | None = None,
                 jump_line: int | None = None) -> None:
        # Work on a copy: Names.rename() rewrites values in place, but the
        # history and saved file must keep the original trace pristine.
        self.original_trace = trace
        trace = copy.deepcopy(trace)
        self.trace = trace
        self.exception = exception
        self.history = list(history) if history is not None else []
        self.history_index = history_index
        # Shared with the recorder: suppressions added here also apply to
        # the next recording. A standalone viewer gets a private one.
        self.settings = settings if settings is not None else _LocalSettings()
        recorded = set(trace.levels)
        # Which detail kinds each view shows; c / s / b toggle them.
        self.show = {
            "steps": {"ccall": "C calls" in recorded, "line": "lines" in recorded, "op": "bytecode" in recorded},
            "flow": {"ccall": "C calls" in recorded, "line": False, "op": False},
        }
        self.show_settings = False
        self.message = ""
        self.settings_cursor = 0
        self.prompt_mode = "filter"
        source = trace.source.strip()
        self.command = source.splitlines()[0] if source else "the command"
        if len(self.command) > 40:
            self.command = self.command[:37] + "..."

        # Measure the run from its first step to its last: the time before
        # and after is ptpython compiling and printing, not traced code.
        events = trace.events
        if events:
            self.start_ns, self.end_ns = events[0].t_ns, events[-1].t_ns
        else:
            self.start_ns = self.end_ns = trace.start_ns
        self.span_ns = self.end_ns - self.start_ns

        self.view = "summary"
        self.show_help = False
        self.show_views = False
        self.help_top = 0
        self.views_cursor = 0
        self.views_top = 0
        self.searching = False
        self.hidden_events: list[bool] = []
        self._pattern_hits: dict[str, int] = {}
        self.hidden_nodes: set[int] = set()
        self._flow_model_signature = None
        self.replay_active = False
        self.replay_playing = False
        self.replay_ids: list[int] = []
        self.replay_pos = 0
        self.replay_speed = REPLAY_DEFAULT_SPEED
        self.replay_handle = None
        self.filter_text = ""

        # Readable names for objects and tasks; values in the trace are
        # rewritten once so every view says Task(tid=1), not Task#1.
        states = ObjectStates(trace)
        self.names = Names(trace, states, self.command)
        rename_trace(trace, self.names)
        self.object_states = ObjectStates(trace)
        self.names.states = self.object_states
        self.changes_at: dict[int, list] = {}
        for c in trace.changes:
            self.changes_at.setdefault(c.event, []).append(c)

        self.profile = build_profile(trace, self.command)
        self.lanes = build_timeline(trace, self.command) if events else []
        self.multi_task = sum(1 for lane in self.lanes if lane.task) > 1
        self.errors = build_errors(trace)
        self.node_events: list[list[int]] = [[] for _ in trace.nodes]
        for i, event in enumerate(events):
            self.node_events[event.node].append(i)
        self.snapshot_at = [i for i, e in enumerate(events) if e.tasks]

        # Per step: gap since the previous step, and the previous step of the
        # same call (to mark which locals changed).
        self.gap_ns = [0] + [events[i].t_ns - events[i - 1].t_ns for i in range(1, len(events))]
        self.slow_gap_ns = max(self.span_ns // 20, 100_000)  # 5% of the run, >= 0.1 ms
        self.max_step_label = max(
            (2 * (len(e.stack) - 1) + len(trace.nodes[e.node].name) for e in events), default=8
        )
        last_seen: dict[int, int] = {}
        self.prev_same_call = []
        for i, e in enumerate(events):
            self.prev_same_call.append(last_seen.get(e.node, -1))
            last_seen[e.node] = i

        self.summary_top = 0
        self._dis_cache: dict = {}

        expand_depth = 10**9 if len(trace.nodes) <= 300 else 2
        self.expanded: set[int] = set()
        for root in trace.roots:
            self._expand_to_depth(root, expand_depth)
        self.tree_rows: list[tuple[int, int]] = []
        self.tree_cursor = 0
        self.tree_top = 0

        self.step_ids: list[int] = []
        self.step_cursor = 0
        self.step_top = 0

        self.lane_cursor = 0
        self.run_cursor = 0

        # Flow and objects.
        self.flow_collapse = True  # one lifeline per task (e expands)
        self.flow_show_folded = False  # trivial rows shown (r)
        self.flow_show_library = False  # library stubs hidden in Flow (u shows)
        self.flow_changes_only = False  # only attribute-change rows (C)
        self.flow_lane = 0
        self._rebuild_flow()
        self._index_lanes()
        # For each coroutine, the task lifeline it runs on (collapsed view).
        self.coro_task: dict[int, str] = {}
        self.coro_root: dict[int, str] = {}
        for node in trace.nodes:
            p = trace.participants[node.owner]
            lane = self.node_lane[node.id]
            if p.kind in SUSPENDABLE and lane >= 0 and node.owner not in self.coro_task:
                label = self.flow_lanes[lane].label
                if self.flow_lanes[lane].pid != node.owner:
                    self.coro_task[node.owner] = label  # runs inside another task
                elif label != self.names(node.owner):
                    self.coro_root[node.owner] = label  # is the task itself
        self.part_events: dict[int, list[int]] = {}
        for i, e in enumerate(events):
            self.part_events.setdefault(trace.nodes[e.node].owner, []).append(i)
        self.attr_cursor = 0
        self.flow_focus = False
        self.flow_ids: list[int] = []
        self.flow_cursor = 0
        self.flow_top = 0
        self.flow_map = False
        self.flow_map_top = 0
        self.flow_map_left = 0
        self._flow_map_cache_key = None
        self._flow_map_cache_lines: list[StyleAndTextTuples] = []
        self.object_rows: list[int] = []
        self.object_cursor = 0
        self.object_top = 0

        self.profile_sort = PROFILE_SORTS[0]
        self.profile_rows: list[FunctionStats] = []
        self.profile_cursor = 0
        self.profile_top = 0

        # New views and interaction state.
        self.multi_thread = len({lane.thread for lane in self.lanes if lane.thread}) > 1
        self.causality = build_causality(trace)
        self.thread_waits = build_thread_waits(trace)
        self.bookmarks: set[int] = set(trace.bookmarks)
        self.notes: dict[int, str] = dict(trace.notes)
        self.marks_only = False
        self.kind_filter: str | None = None
        self.show_history = False
        self.show_value = False
        self.value_text = ""
        self.value_top = 0
        self.history_cursor = len(self.history) - 1 if self.history else 0
        self.source_files: list[str] = []
        self.source_file_index = 0
        self.source_cursor = 0
        self.source_top = 0
        self._source_stats: dict[str, dict[int, list]] = {}
        self._source_cache: dict[str, tuple[list[str], list[list[tuple[str, str]]]]] = {}
        self.source_file = ""
        self._build_source_files()
        self.memory_all = list(trace.memory.stats) if trace.memory is not None else []
        self.memory_rows = list(self.memory_all)
        self.memory_cursor = 0
        self.memory_top = 0
        self.compile_events = sorted(
            getattr(trace, "compile_events", ()), key=lambda c: c.dur_ns, reverse=True)
        self.os_all = sorted(getattr(trace, "os_events", ()), key=lambda e: e.t_ns)
        self.os_rows: list = []
        self.os_cursor = 0
        self.os_top = 0
        profile = getattr(trace, "c_stacks", None)
        self.c_stack_profile = profile
        self.c_samples = sorted(profile.samples, key=lambda s: s.t_ns) if profile else []
        self.c_rows: list = []
        self.c_cursor = 0
        self.c_top = 0
        self.sampling_stats: list = []
        self.flame_rows: list[tuple[int, object]] = []
        self.flame_cursor = 0
        self.flame_top = 0
        self._build_sampling()

        self._apply_filter()
        self.failing_event = None
        if jump_name is not None and events:
            self.failing_event = self._find_frame_event(jump_name, jump_line)
            if self.failing_event is not None:
                self.view = "steps"
                self._goto_event(self.failing_event)
        elif jump_to_exception and events:
            self.failing_event = self._find_exception_event()
            if self.failing_event is not None:
                self.view = "steps"
                self._goto_event(self.failing_event)
        elif start_event is not None and events:
            self.view = "steps"
            self._goto_event(start_event)
        elif exception is not None and events:
            self.failing_event = self._find_exception_event()

        self.search_buffer = Buffer(multiline=False)
        self.app: Application[None] = Application(
            layout=self._create_layout(),
            key_bindings=self._create_key_bindings(),
            style=STYLE,
            full_screen=True,
            mouse_support=True,
            input=input,
            output=output,
        )

    def _sync_annotations(self) -> None:
        self.original_trace.bookmarks = tuple(sorted(self.bookmarks))
        self.original_trace.notes = dict(self.notes)

    def _invalidate(self) -> None:
        app = getattr(self, "app", None)
        if app is not None:
            try:
                app.invalidate()
            except Exception:
                pass

    async def run_async(self, **kwargs):
        try:
            return await self.app.run_async(**kwargs)
        finally:
            self._cancel_replay_timer()
            self._sync_annotations()

    def run(self, **kwargs):
        try:
            return self.app.run(**kwargs)
        finally:
            self._cancel_replay_timer()
            self._sync_annotations()

    # ====================================================== source / sampling

    def _build_source_files(self) -> None:
        counts: dict[str, int] = {}
        for e in self.trace.events:
            node = self.trace.nodes[e.node]
            counts[node.filename] = counts.get(node.filename, 0) + 1
        for node in self.trace.nodes:
            counts.setdefault(node.filename, 0)
        files = []
        for filename in sorted(counts, key=lambda f: (-counts[f], f)):
            try:
                lines = linecache.getlines(filename)
            except Exception:
                lines = []
            if lines:
                files.append(filename)
        self.source_files = files
        if files:
            self.source_file = files[0]

    def _source_lines(self, filename: str):
        cached = self._source_cache.get(filename)
        if cached is None:
            try:
                text = "".join(linecache.getlines(filename))
            except Exception:
                text = ""
            lines = text.splitlines()
            cached = (lines, SOURCE.lex_lines(text))
            self._source_cache[filename] = cached
        return cached

    def _line_stats(self, filename: str) -> dict[int, list]:
        cached = self._source_stats.get(filename)
        if cached is not None:
            return cached
        events = self.trace.events
        nodes = self.trace.nodes
        data: dict[int, list] = {}
        for i, e in enumerate(events):
            node = nodes[e.node]
            if node.filename != filename:
                continue
            line = e.lines[-1] if e.lines else node.firstlineno
            if not line:
                continue
            item = data.setdefault(line, [0, 0, -1, 0])
            item[0] += 1
            if i + 1 < len(events):
                item[1] += max(events[i + 1].t_ns - e.t_ns, 0)
            item[2] = i
            if e.marks or i in self.bookmarks or i in self.notes:
                item[3] += 1
        self._source_stats[filename] = data
        return data

    def _build_sampling(self) -> None:
        profile = self.trace.sampling
        if profile is None:
            return
        try:
            S = _load_helper("trace_sampling")
        except Exception:
            return
        self.sampling_stats = S.summarize_samples(profile)
        root = S.build_flame(profile)

        rows: list[tuple[int, object]] = []

        def walk(node, depth: int) -> None:
            rows.append((depth, node))
            children = sorted(node.children.values(), key=lambda n: n.samples, reverse=True)
            for child in children:
                walk(child, depth + 1)

        for child in sorted(root.children.values(), key=lambda n: n.samples, reverse=True):
            walk(child, 0)
        self.flame_rows = rows

    # ============================================================ filters etc

    # ============================================================ filter

    def _matches(self, *texts: str) -> bool:
        if not self.filter_text:
            return True
        if self._filter_re is not None:
            return any(self._filter_re.search(t) for t in texts)
        needle = self.filter_text.lower()
        return any(needle in t.lower() for t in texts)

    def _compute_hidden(self) -> None:
        """Calls and steps matching a suppression pattern, hidden from views.

        Same rules as recording: a matching function, or a call made from a
        matching location, hides that call and everything under it.
        """
        t, st = self.trace, self.settings
        nodes = t.nodes
        hidden: set[int] = set()
        if st.suppress:
            for node in nodes:  # parents come before children
                if node.parent is not None and node.parent in hidden:
                    hidden.add(node.id)
                    continue
                if st.function_rule(node.name):
                    hidden.add(node.id)
                    continue
                first = t.events[node.first_event] if node.first_event < len(t.events) else None
                if first is not None and len(first.stack) >= 2 and len(first.lines) >= 2:
                    caller = nodes[first.stack[-2]]
                    if st.location_rule(caller.filename, first.lines[-2]):
                        hidden.add(node.id)
        self.hidden_nodes = hidden
        hits: dict[str, int] = {}
        for node in nodes:
            if node.id in hidden:
                rule = st.function_rule(node.name) if st.suppress else None
                if rule:
                    hits[rule] = hits.get(rule, 0) + 1
        self._pattern_hits = hits
        self.hidden_events = [
            e.node in hidden or bool(
                st.suppress and e.kind in ("line", "op", "ccall")
                and st.location_rule(nodes[e.node].filename, e.lines[-1] if e.lines else 0)
            )
            for e in t.events
        ]

    def _shown(self, view: str, i: int) -> bool:
        e = self.trace.events[i]
        if self.hidden_events[i]:
            return False
        if self.kind_filter is not None and e.kind != self.kind_filter:
            return False
        if self.marks_only and not (e.marks or i in self.bookmarks or i in self.notes):
            return False
        # An attribute change is important enough to show in Flow even when
        # its event kind (usually a statement) is otherwise hidden there.
        if view == "flow" and e.changed:
            return True
        kinds = self.show.get(view)
        return kinds is None or kinds.get(e.kind, True)

    def _apply_filter(self) -> None:
        t = self.trace
        nodes = t.nodes
        self._filter_re = None
        if self.filter_text:
            try:
                self._filter_re = re.compile(self.filter_text, re.IGNORECASE)
            except re.error:
                self._filter_re = None
        self._compute_hidden()
        replay_cutoff = self._replay_cutoff()
        flow_signature = (tuple(self.settings.suppress), self.replay_active, replay_cutoff)
        if flow_signature != self._flow_model_signature:
            # Suppression changes which participants own any visible rows, and
            # replay changes the historical cutoff. Rebuilding omits lifelines
            # with no remaining events; ordinary filtering below then works on
            # the compact Flow model.
            self._flow_model_signature = flow_signature
            self._rebuild_flow()
            self._index_lanes()
        # Steps: keep the cursor on the same step when possible.
        current = self.step_ids[self.step_cursor] if self.step_ids else 0
        self.step_ids = [
            i for i, e in enumerate(t.events)
            if self._shown("steps", i)
            and self._matches(nodes[e.node].name, e.value, e.kind, e.task or "")
        ]
        self.step_cursor = max(bisect_right(self.step_ids, current) - 1, 0)
        # Flow: steps whose message or lifelines match, optionally only those
        # touching the selected lifeline.
        if self.flow_lanes:
            current_flow = self.flow_ids[self.flow_cursor] if self.flow_ids else 0
            lanes = self.flow_lanes
            replay_cutoff = self._replay_cutoff()
            self.flow_ids = [
                i for i, row in enumerate(self.flow_rows)
                if self._shown("flow", i)
                and (replay_cutoff is None or i <= replay_cutoff)
                and (self.flow_show_library or not row.library)
                and (self.flow_show_folded or not row.folded)
                and (not self.flow_changes_only or bool(t.events[i].changed))
                and (not self.flow_focus or self._flow_involves(i, self.flow_lane))
                and self._matches(row.label,
                                  lanes[row.dst].label if row.dst >= 0 else "the prompt",
                                  lanes[row.src].label if row.src >= 0 else "")
            ]
            self.flow_cursor = max(bisect_right(self.flow_ids, current_flow) - 1, 0)
        else:
            self.flow_ids = []
            self.flow_cursor = 0
        # Objects: tracked objects first, then coroutines and generators.
        parts = t.participants
        self.object_rows = [
            p.id for p in sorted(parts, key=lambda p: (p.kind != "object", p.id))
            if p.kind in ("object", "coroutine", "generator", "async generator")
            and self._matches(self.names(p.id), p.type_name,
                              *(self.object_states.state_at(p.id, len(t.events)) or {}).keys(),
                              *(self.object_states.state_at(p.id, len(t.events)) or {}).values())
        ]
        self.object_cursor = min(self.object_cursor, max(len(self.object_rows) - 1, 0))
        # Profile.
        self.profile_rows = [
            f for f in self.profile.functions
            if self._matches(f.name, f.location)
            and not (f.nodes and all(n in self.hidden_nodes for n in f.nodes))
        ]
        self._sort_profile()
        self.profile_cursor = 0
        # Memory.
        self.memory_rows = [s for s in self.memory_all
                            if self._matches(s.filename, str(s.line))]
        self.memory_cursor = min(self.memory_cursor, max(len(self.memory_rows) - 1, 0))
        # OS audit/syscall rows.
        self.os_rows = [
            event for event in self.os_all
            if self._matches(event.source, event.name, event.args, event.result,
                             event.thread or "")
        ]
        self.os_cursor = min(self.os_cursor, max(len(self.os_rows) - 1, 0))
        self.c_rows = [
            sample for sample in self.c_samples
            if self._matches(sample.comm, str(sample.tid),
                             *(frame.name for frame in sample.frames),
                             *(frame.module for frame in sample.frames))
        ]
        self.c_cursor = min(self.c_cursor, max(len(self.c_rows) - 1, 0))
        # Tree: matching calls plus their ancestors.
        if self.filter_text:
            keep: set[int] = set()
            for node in nodes:
                if self._matches(node.name, node.args, node.result or "", node.exception or ""):
                    n: int | None = node.id
                    while n is not None and n not in keep:
                        keep.add(n)
                        n = nodes[n].parent
            self.tree_keep: set[int] | None = keep
            self.expanded |= {n for n in keep if nodes[n].children}
        else:
            self.tree_keep = None
        if self.marks_only:
            marked: set[int] = set()
            for i, e in enumerate(t.events):
                if e.marks or i in self.bookmarks or i in self.notes:
                    n: int | None = e.node
                    while n is not None and n not in marked:
                        marked.add(n)
                        n = nodes[n].parent
            self.tree_keep = marked if self.tree_keep is None else (self.tree_keep & marked)
            self.expanded |= {n for n in self.tree_keep if nodes[n].children}
        self._rebuild_tree_rows()
        self.tree_cursor = min(self.tree_cursor, max(len(self.tree_rows) - 1, 0))

    # ============================================================ layout

    def _size(self):
        return self.app.output.get_size()

    def _body_height(self) -> int:
        return max(self._size().rows - 2, 1)

    def _left_width(self) -> int:
        ratio = 0.38 if self.view == "objects" else 0.62
        return max(int(self._size().columns * ratio), 30)

    def _create_layout(self) -> Layout:
        single_view = Condition(lambda: self._overlay() or self.view == "summary")
        flow_view = Condition(lambda: not self._overlay() and self.view == "flow"
                              and not self.flow_map)
        map_view = Condition(lambda: not self._overlay() and self.view == "flow"
                             and self.flow_map)
        searching = Condition(lambda: self.searching)
        header = Window(FormattedTextControl(self._header), height=1, style="class:header")
        footer = Window(FormattedTextControl(self._footer), height=1, style="class:footer")
        self.search_window = Window(
            BufferControl(self.search_buffer),
            height=1,
            get_line_prefix=lambda line, wrap: [(f"class:{'error' if self.prompt_mode == 'note' else 'filter'}", {
                "suppress": " suppress (e.g. Kernel.handle, *.event, file.py:42): ",
                "focus": " also trace module/package: ",
                "watch": " watch expression (e.g. task.state, len(queue)): ",
                "tracepoint": " tracepoint function or file:line: ",
                "stop": " stop when (safe expression): ",
                "note": " note for this step: ",
                "goto": " go to step / time / percent (e.g. 42, 1.5s, 50%): ",
                "export_html": " write HTML report (with walkthrough) to: ",
                "export_json": " write trace JSON to: ",
            }.get(self.prompt_mode, " filter: "))],
        )
        self.single_window = single = Window(
            FormattedTextControl(self._single_pane, focusable=True, show_cursor=False), wrap_lines=True)
        self.left_window = Window(
            FormattedTextControl(self._left_pane, focusable=True, show_cursor=False),
            wrap_lines=False,
            width=lambda: Dimension.exact(self._left_width()),
        )
        right = Window(FormattedTextControl(self._right_pane), wrap_lines=False)
        sep = Window(width=1, char="│", style="class:sep")
        self.flow_window = Window(
            FormattedTextControl(self._flow_diagram, focusable=True, show_cursor=False),
            wrap_lines=False,
        )
        self.map_window = Window(
            FormattedTextControl(self._flow_map_pane, focusable=True, show_cursor=False),
            wrap_lines=False,
        )
        flow = HSplit(
            [
                self.flow_window,
                Window(height=1, char="\u2500", style="class:sep"),
                VSplit(
                    [
                        Window(FormattedTextControl(self._flow_message_pane), wrap_lines=False,
                               width=lambda: Dimension.exact(self._size().columns // 2)),
                        Window(width=1, char="\u2502", style="class:sep"),
                        Window(FormattedTextControl(self._flow_state_pane), wrap_lines=False),
                    ],
                    height=lambda: Dimension.exact(self._flow_details_height()),
                ),
            ]
        )
        body = HSplit(
            [
                ConditionalContainer(single, filter=single_view),
                ConditionalContainer(self.map_window, filter=map_view),
                ConditionalContainer(flow, filter=flow_view),
                ConditionalContainer(VSplit([self.left_window, sep, right]),
                                     filter=~single_view & ~flow_view & ~map_view),
            ]
        )
        return Layout(
            HSplit(
                [
                    header,
                    body,
                    ConditionalContainer(footer, filter=~searching),
                    ConditionalContainer(self.search_window, filter=searching),
                ]
            ),
            focused_element=self.left_window,
        )

    def _header(self) -> StyleAndTextTuples:
        if self.trace.sampling is not None and not self.trace.events:
            count = f"{self.trace.sampling.count} samples"
        else:
            count = f"{plural(len(self.trace.nodes), 'call')}, {plural(len(self.trace.events), 'step')}"
        base: StyleAndTextTuples = [
            ("bold", f" {self.command}"),
            ("", f"   {duration(self.span_ns)}, {count}   "),
        ]
        key_for = {name: key for key, name in VIEW_KEYS.items()}
        tabs: StyleAndTextTuples = []
        for name in VIEWS:
            style = "class:tab.active" if name == self.view and not self.show_help else "class:tab"
            tabs.append((style, f" {key_for[name]} {VIEW_TITLES.get(name, name.capitalize())} "))

        extra: StyleAndTextTuples = []
        if self.trace.sampling is not None:
            extra.append(("class:dim", f"  {self.trace.sampling.count} samples"))
        if self.view == "flow" and self.flow_map:
            extra.append(("class:mark", "   map"))
        if self.filter_text:
            extra.append(("", f"   filter: '{self.filter_text}'"))
        if self.kind_filter:
            extra.append(("class:filter", f"   kind: {self.kind_filter}"))
        if self.marks_only:
            extra.append(("class:mark", "   marked only"))
        if self.bookmarks or self.notes:
            extra.append(("class:mark", f"   ★{len(self.bookmarks)} note {len(self.notes)}"))
        if self.hidden_nodes:
            extra.append(("class:hidden", f"   {len(self.hidden_nodes)} calls suppressed (S)"))
        if self.replay_active and self.replay_ids:
            total = len(self.replay_ids)
            finished = self.replay_pos >= total - 1 and not self.replay_playing
            marker = "▶" if self.replay_playing else ("■" if finished else "⏸")
            extra.append(("class:mark",
                          f"   {marker} replay {self.replay_pos + 1}/{total} {self.replay_speed:g}x"))
        if self.message:
            extra.append(("class:filter", f"   {self.message}"))

        def width(parts: StyleAndTextTuples) -> int:
            return sum(len(text) for _, text in parts)

        columns = self._size().columns
        # A twelve-entry tab bar cannot fit in an 80-column terminal. Keep it
        # when it fits; otherwise show only the active view and point at the
        # `V` chooser. Every view and key remains available.
        show_tabs = not (self.show_help or self.show_views)
        if show_tabs and width(base + tabs + extra) <= columns:
            return base + tabs + extra
        current = VIEW_TITLES.get(self.view, self.view.capitalize())
        return (base
                + [("class:tab.active", f" {key_for[self.view]} {current} "),
                   ("class:dim", " V views ")]
                + extra)

    def _footer(self) -> StyleAndTextTuples:
        if self.show_settings:
            return [("", " c l b m u A n record levels   p mode   i focus   w watch   t tracepoint   o stop   a suppress   d delete   j/k move   S q Esc close")]
        if self.show_help:
            return [("", " j/k scroll   g/G top/bottom   ? q Esc close guide")]
        if self.show_views:
            return [("", " j/k choose   Enter open view   V q Esc close")]
        if self.show_history:
            return [("", " j/k choose   Enter open   q/Esc close")]
        if self.show_value:
            return [("", " j/k scroll   y copy via terminal clipboard   v/Esc close")]
        if self.replay_active:
            return [("", " replay:  Space pause/play   +/- speed   P exit   ? guide   q quit")]
        if self.view == "flow" and self.flow_map:
            return [("", " Flow map  j/k scroll  h/l pan  g/G  P replay  M sequence  ? guide  q quit")]
        view_keys = {
            "flow": "j/k step  h/l or [ ] lifeline  f only it" + (" (on)" if self.flow_focus else "")
                    + "  n/N changes  C only changes" + (" (on)" if self.flow_changes_only else "")
                    + "  e " + ("expand chains" if self.flow_collapse else "group by task")
                    + "  r " + ("hide" if self.flow_show_folded else "show") + " trivial"
                    + "  u libs" + (" (on)" if self.flow_show_library else "")
                    + "  Enter steps",
            "objects": "j/k object  [ ] attribute  Enter show in Flow",
            "summary": "j/k scroll",
            "tree": "j/k move  h/l fold/unfold  E/C all  Enter steps",
            "steps": "j/k step  o over  u out  n/N same call  t tree",
            "timeline": "j/k lane  h/l run  Enter steps",
            "profile": f"j/k move  s sort ({self.profile_sort})  Enter tree",
            "source": "j/k line  [ ] file  Enter steps at line  o open value",
            "memory": "j/k allocation  Enter source line",
            "flame": "j/k frame  details on the right",
            "os": "j/k event  Enter nearest Python step",
            "cstacks": "j/k sample  Enter nearest Python step",
        }[self.view]
        full_keys = view_keys
        if self.view in ("steps", "flow"):
            full_keys += "  c s b C calls/lines/bytecode  . , event kind  Space/P replay"
        if self.view == "flow":
            full_keys += "  M map" if not self.flow_map else "  M sequence"
        if self.view in ("tree", "steps", "flow", "profile"):
            full_keys += "  x suppress"
        if self.view in ("tree", "steps", "flow", "profile", "source"):
            full_keys += "  i focus module"
        if self.view in FILTERABLE:
            full_keys += "  / filter" + ("  Esc clear" if self.filter_text else "")
        full_keys += "  m marked  B bookmark  a note  v value  H history  : goto  W HTML  J JSON"
        if self.exception is not None:
            full_keys += "  c-e exception"
        full = f" {full_keys}   S settings  V views  ? guide  q quit"
        if len(full) <= self._size().columns:
            return [("", full)]
        # Keep the context keys readable in an 80-column terminal. The full
        # key reference lives in the `?` guide.
        short = f" {VIEW_SHORT_KEYS[self.view]}  ? guide  S settings  q quit"
        return [("", short)]

    def _overlay(self) -> bool:
        return (self.show_help or self.show_views or self.show_settings
                or self.show_history or self.show_value)

    def _focus_main(self, app) -> None:
        if self._overlay() or self.view == "summary":
            app.layout.focus(self.single_window)
        elif self.view == "flow":
            app.layout.focus(self.map_window if self.flow_map else self.flow_window)
        else:
            app.layout.focus(self.left_window)

    def _single_pane(self) -> StyleAndTextTuples:
        if self.show_settings:
            return self._settings_pane()
        if self.show_help:
            return self._help_pane()
        if self.show_views:
            return self._views_pane()
        if self.show_history:
            return self._history_pane()
        if self.show_value:
            return self._value_pane()
        lines = self._summary_lines()
        height = self._body_height()
        self.summary_top = max(0, min(self.summary_top, len(lines) - height))
        out: StyleAndTextTuples = []
        for line in lines[self.summary_top : self.summary_top + height]:
            out.extend(line)
            out.append(("", "\n"))
        return out

    def _left_pane(self) -> StyleAndTextTuples:
        return {
            "tree": self._tree_lines,
            "steps": self._step_lines,
            "timeline": self._timeline_lines,
            "profile": self._profile_lines,
            "objects": self._objects_lines,
            "source": self._source_pane,
            "memory": self._memory_lines,
            "flame": self._flame_lines,
            "os": self._os_lines,
            "cstacks": self._cstack_lines,
        }.get(self.view, lambda: [])()

    def _right_pane(self) -> StyleAndTextTuples:
        if not self.trace.events:
            return [("class:dim", " Nothing was recorded.\n")]
        return {
            "tree": self._node_details,
            "steps": self._step_details,
            "timeline": self._lane_details,
            "profile": self._function_details,
            "objects": self._object_details,
            "source": self._source_details,
            "memory": self._memory_details,
            "flame": self._flame_details,
            "os": self._os_details,
            "cstacks": self._cstack_details,
        }.get(self.view, lambda: [])()

    # ============================================================== help

    def _settings_rows(self):
        st = self.settings
        rows: list[tuple[str, object]] = [
            ("c_calls", True), ("lines", True), ("bytecode", True), ("memory", True),
            ("library_stubs", True), ("audit", True), ("c_stacks", True),
            ("mode", True),
        ]
        for pattern in getattr(st, "focus", ()):
            rows.append(("focus", pattern))
        for expression in getattr(st, "watchpoints", ()):
            rows.append(("watch", expression))
        for point in getattr(st, "tracepoints", ()):
            rows.append(("tracepoint", point))
        for condition in getattr(st, "stop_conditions", ()):
            rows.append(("stop", condition))
        for pattern in st.suppress:
            rows.append(("suppress", pattern))
        self.settings_cursor = min(self.settings_cursor, max(len(rows) - 1, 0))
        return rows

    def _settings_pane(self) -> StyleAndTextTuples:
        st, t = self.settings, self.trace
        recorded = set(t.levels)
        rows = self._settings_rows()
        out: StyleAndTextTuples = [
            ("class:title", " Trace settings\n"),
            ("class:dim", "   Recording options apply to the next recording; suppressions also hide calls\n"
                          "   in this trace now.  j/k selects, d deletes the selected item.\n\n"),
            ("class:title", " Record\n"),
        ]
        for k, (kind, value) in enumerate(rows):
            selected = k == self.settings_cursor
            if kind in ("c_calls", "lines", "bytecode", "memory", "library_stubs",
                        "audit", "c_stacks"):
                key = {"c_calls": "c", "lines": "l", "bytecode": "b", "memory": "m",
                       "library_stubs": "u", "audit": "A", "c_stacks": "n"}[kind]
                labels = {"c_calls": "C calls", "lines": "lines", "bytecode": "bytecode",
                          "memory": "memory", "library_stubs": "lib stubs",
                          "audit": "OS audit", "c_stacks": "C stacks"}
                what = {
                    "c_calls": "calls into C code with time",
                    "lines": "every statement, with locals; attribute changes per statement",
                    "bytecode": "every instruction executed (very detailed, slow)",
                    "memory": "net Python allocations (tracemalloc), shown in the Memory view",
                    "library_stubs": "library call/return boundaries; i then focuses a module",
                    "audit": "Python-visible OS actions (open, sockets, subprocess, ...)",
                    "c_stacks": "CPython/native C stacks via perf (Linux/WSL)",
                }[kind]
                on = bool(getattr(st, kind))
                note = "  (in this trace)" if labels[kind] in recorded else ""
                line: StyleAndTextTuples = [
                    ("class:name" if on else "", f"   {'[x]' if on else '[ ]'} {labels[kind]:<10}"),
                    ("class:filter", f"{key:<3}"),
                    ("class:dim", f"{what}{note}"),
                ]
            elif kind == "mode":
                line = [("class:name", f"   mode: {getattr(st, 'mode', 'events'):<8}"),
                        ("class:filter", "p  "),
                        ("class:dim", "p cycles events -> both -> sample for the next recording")]
            elif kind == "focus":
                line = [("class:name", f"   + {fit(value, 32)}"),
                        ("class:dim", "  also trace this module/package")]
            elif kind == "watch":
                initial = t.watch_initial.get(value)
                line = [("class:name", f"   w {fit(value, 32)}"),
                        ("class:dim", "  watch expression" + (f", now {initial}" if initial else ""))]
            elif kind == "tracepoint":
                pattern = getattr(value, "pattern", str(value))
                action = getattr(value, "action", "mark")
                cond = getattr(value, "condition", "")
                line = [("class:name", f"   t {fit(pattern, 32)}"),
                        ("class:dim", f"  {action}" + (f" if {cond}" if cond else ""))]
            elif kind == "stop":
                line = [("class:name", f"   o {fit(value, 32)}"),
                        ("class:dim", "  stop condition")]
            else:
                skipped = t.suppressed.get(value, 0)
                hidden = self._pattern_hits.get(value, 0)
                notes = []
                if skipped:
                    notes.append(f"{plural(skipped, 'call')} skipped while recording")
                if hidden:
                    notes.append(f"{plural(hidden, 'call')} hidden in this trace")
                line = [("class:name", f"   x {fit(value, 32)}"),
                        ("class:dim", "  " + ("; ".join(notes) if notes else "no match in this trace"))]
            if selected:
                line = [(f"{sty} class:sel", tx) for sty, tx in line]
            out.extend(line)
            out.append(("", "\n"))
        out.append(("", "\n"))
        out.append(("class:title", " Add\n"))
        out.append(("class:dim",
                    "   i focus module/package   w watch expression   t tracepoint   o stop condition\n"
                    "   a suppress pattern       c/l/b/m/u/A/n record levels\n"))
        out.append(("class:dim",
                    "   Suppress patterns: a function's qualified name (Kernel.handle, *.event) or\n"
                    "   a statement's location (tinyloop.py:42, <repl-3>:5). A suppressed call still\n"
                    "   runs, and everything it calls is suppressed with it.\n"
                    "   Watches, tracepoints and stop conditions are evaluated in a safe expression\n"
                    "   subset (names, attributes, comparisons, len(), ...) at each recorded step.\n"))
        return out

    def _history_pane(self) -> StyleAndTextTuples:
        out: StyleAndTextTuples = [
            ("class:title", " Trace history\n"),
            ("class:dim", "   newest first; Enter opens the selected trace in this viewer\n\n"),
        ]
        if not self.history:
            out.append(("class:dim", "   no traces in history\n"))
            return out
        for k in range(len(self.history) - 1, -1, -1):
            trace = self.history[k]
            command = (trace.source.strip().splitlines() or ["the command"])[0]
            now = "  * current" if self.history_index == k else ""
            root = trace.nodes[trace.roots[0]] if trace.roots else None
            failed = "  FAILED" if root is not None and root.exception else ""
            line = [
                ("class:name", f" {k + 1:>3}  "),
                ("", fit(command, 44)),
                ("class:dim", f"  {duration(trace.duration_ns)}  {len(trace.nodes)} calls"),
                ("class:error" if failed else "class:dim", failed + now),
            ]
            if k == self.history_cursor:
                line = [(f"{sty} class:sel", tx) for sty, tx in line]
            out.extend(line)
            out.append(("", "\n"))
        return out

    def _current_event_index(self) -> int | None:
        if not self.trace.events:
            return None
        if self.view == "steps" and self.step_ids:
            return self.step_ids[self.step_cursor]
        if self.view == "flow":
            if self.flow_ids:
                return self.flow_ids[self.flow_cursor]
            return None
        if self.view == "tree":
            node = self._selected_node()
            if node is not None and self.node_events[node.id]:
                return self.node_events[node.id][0]
            return None
        if self.view == "source":
            line = self.source_cursor + 1
            for i, e in enumerate(self.trace.events):
                node = self.trace.nodes[e.node]
                if node.filename == self.source_file and (e.lines[-1] if e.lines else 0) == line:
                    return i
            return None
        if self.view == "objects" and self.object_rows:
            return self.trace.participants[self.object_rows[self.object_cursor]].first_event
        if self.view == "timeline" and self.lanes:
            lane = self.lanes[self.lane_cursor]
            if lane.runs:
                return lane.runs[self.run_cursor].first_event
        if self.view == "memory" and self.memory_rows:
            stat = self.memory_rows[self.memory_cursor]
            for i, e in enumerate(self.trace.events):
                node = self.trace.nodes[e.node]
                line = e.lines[-1] if e.lines else 0
                if node.filename == stat.filename and line == stat.line:
                    return i
        if self.view == "os" and self.os_rows:
            event = self.os_rows[self.os_cursor]
            if 0 <= event.step < len(self.trace.events):
                return event.step
        if self.view == "cstacks" and self.c_rows:
            sample = self.c_rows[self.c_cursor]
            if 0 <= sample.step < len(self.trace.events):
                return sample.step
        return None

    def _activate_view(self, name: str) -> None:
        if name == "source":
            i = self._current_event_index()
            if i is not None:
                self._source_set_file(self.trace.nodes[self.trace.events[i].node].filename)
        self.view = name

    def _open_value(self) -> None:
        i = self._current_event_index()
        if i is None:
            self.message = "select a step first"
            return
        e = self.trace.events[i]
        node = self.trace.nodes[e.node]
        line = e.lines[-1] if e.lines else 0
        chunks = [
            f"Step {i + 1}: {e.kind}  {node.name}",
            f"{node.filename}:{line}   {self._at(e.t_ns)}"
            + (f"   task {e.task}" if e.task else "")
            + (f"   thread {e.thread}" if e.thread else ""),
            "",
            "Value:",
            e.full or e.value or "(none)",
        ]
        if e.marks:
            chunks += ["", "Marks:"] + [f"  {m}" for m in e.marks]
        if i in self.bookmarks:
            chunks.append("Bookmarked (b toggles)")
        if i in self.notes:
            chunks += ["", "Note:", self.notes[i]]
        if e.locals:
            chunks += ["", "Locals:"] + [f"  {k} = {v}" for k, v in e.locals]
        if e.tasks:
            chunks += ["", "Tasks:"] + [
                f"  {st.name} [{st.state}] {' / '.join(st.coroutines)}"
                + (f" on {st.waiting_on}" if st.waiting_on else "")
                for st in e.tasks
            ]
        self.value_text = "\n".join(chunks)
        self.value_top = 0
        self.show_history = False
        self.show_help = self.show_settings = self.show_views = False
        self.show_value = True

    def _value_pane(self) -> StyleAndTextTuples:
        width = max(self._size().columns - 4, 20)
        lines = []
        for raw in self.value_text.splitlines() or [""]:
            lines.extend(_wrap(raw, width) or [""])
        height = self._body_height() - 1
        self.value_top = max(0, min(self.value_top, max(len(lines) - height, 0)))
        out: StyleAndTextTuples = [("class:title", " Value (full recorded representation)\n")]
        for line in lines[self.value_top : self.value_top + height - 1]:
            out.append(("", line + "\n"))
        return out

    def _export_current(self, kind: str, path: str) -> None:
        store = _load_helper("trace_store")
        self.trace.bookmarks = tuple(sorted(self.bookmarks))
        self.trace.notes = dict(self.notes)
        if not path:
            path = "ptpython-lens.html" if kind == "html" else "ptpython-lens.json"
        try:
            if kind == "html":
                result = store.export_html(self.trace, path)
            else:
                result = store.save_trace(self.trace, path)
            self.message = f"wrote {result}"
        except OSError as error:
            self.message = f"export failed: {error}"

    def _copy_value(self, event) -> None:
        text = self.value_text
        try:
            event.app.clipboard.set_text(text)
        except Exception:
            pass
        try:
            token = base64.b64encode(text.encode("utf-8")).decode("ascii")
            event.app.output.write_raw(f"\x1b]52;c;{token}\x07")
        except Exception:
            pass
        self.message = "copied value (OSC 52 terminal clipboard)"

    def _goto_spec(self, spec: str) -> None:
        """Go to a 1-based step, a percentage (50%) or an offset (1.5s)."""
        spec = spec.strip()
        events = self.trace.events
        if not events or not spec:
            return
        index = None
        try:
            if spec.endswith("%"):
                frac = max(0.0, min(float(spec[:-1]) / 100.0, 1.0))
                target = self.start_ns + int(self.span_ns * frac)
                times = [e.t_ns for e in events]
                index = max(bisect_right(times, target) - 1, 0)
            elif spec.lower().endswith(("ms", "us", "s")):
                suffixes = {"ms": 1_000_000, "us": 1_000, "s": 1_000_000_000}
                suffix = next(s for s in ("ms", "us", "s") if spec.lower().endswith(s))
                offset = float(spec[: -len(suffix)]) * suffixes[suffix]
                target = self.start_ns + int(offset)
                times = [e.t_ns for e in events]
                index = max(bisect_right(times, target) - 1, 0)
            else:
                number = int(spec)
                index = max(min(number - 1, len(events) - 1), 0)
        except (ValueError, IndexError):
            self.message = f"cannot parse destination {spec!r}"
            return
        if index is None:
            return
        if self.filter_text or self.kind_filter or self.marks_only:
            self.filter_text = ""
            self.kind_filter = None
            self.marks_only = False
            self._apply_filter()
        self._goto_event(index)
        self.view = "steps"
        self.message = f"step {index + 1}"

    def _find_frame_event(self, name: str, line: int | None) -> int | None:
        """The event for a particular frame selected in the exception viewer."""
        best = None
        for i, e in enumerate(self.trace.events):
            node = self.trace.nodes[e.node]
            if node.name != name:
                continue
            best = i
            if line is None or (e.lines and e.lines[-1] == line):
                return i
        return best

    def _find_exception_event(self) -> int | None:
        """Index of the final unwind for self.exception, for F9 -> F7 jumps."""
        trace = self.trace
        if not trace.events:
            return None
        wanted = ""
        if self.exception is not None:
            try:
                wanted = f"{type(self.exception).__name__}: {self.exception}"
            except Exception:
                wanted = type(self.exception).__name__
        candidates = []
        for i, e in enumerate(trace.events):
            if e.kind != "unwind" or not trace.nodes[e.node].exception:
                continue
            exc = trace.nodes[e.node].exception
            if not wanted or exc == wanted or exc.split(":", 1)[0] == wanted.split(":", 1)[0]:
                candidates.append(i)
        if candidates:
            # Prefer the deepest failing node, then the latest one.
            return max(candidates, key=lambda i: (len(trace.events[i].stack), i))
        for i in range(len(trace.events) - 1, -1, -1):
            if trace.events[i].kind in ("raise", "unwind"):
                return i
        return None

    def _focusable_node(self):
        """The node the current view is pointing at, for module focus."""
        if self.view == "tree":
            return self._selected_node()
        if self.view in ("steps", "flow"):
            index = self._current_event_index()
            if index is not None:
                return self.trace.nodes[self.trace.events[index].node]
        if self.view == "profile" and self.profile_rows:
            f = self.profile_rows[self.profile_cursor]
            if f.nodes:
                return self.trace.nodes[f.nodes[0]]
        if self.view == "source":
            ids = self._source_events_at_line()
            if ids:
                return self.trace.nodes[self.trace.events[ids[0]].node]
        return None

    @staticmethod
    def _module_pattern(filename: str) -> str:
        """Best import name for a file, falling back to its path."""
        try:
            real = os.path.realpath(filename)
            for name, module in list(sys.modules.items()):
                candidate = getattr(module, "__file__", None)
                if candidate and os.path.realpath(candidate) == real:
                    return name.split(".")[0]
        except Exception:
            pass
        return filename

    def _selected_function(self) -> str | None:
        """Qualified name of the function on the selected row, if any."""
        t = self.trace
        if self.view == "tree":
            node = self._selected_node()
            return node.name if node is not None and not is_command(node) else None
        if self.view in ("steps", "flow"):
            ids = self.step_ids if self.view == "steps" else self.flow_ids
            cursor = self.step_cursor if self.view == "steps" else self.flow_cursor
            if not ids:
                return None
            node = t.nodes[t.events[ids[cursor]].node]
            return None if is_command(node) else node.name
        if self.view == "profile" and self.profile_rows:
            f = self.profile_rows[self.profile_cursor]
            return None if f.pseudo or f.location == "C" else f.name
        return None

    def _help_lines(self) -> list[StyleAndTextTuples]:
        width = max(self._size().columns - 4, 40)
        out: list[StyleAndTextTuples] = []

        def raw(style: str, text: str, indent: str = "  ") -> None:
            for part in _wrap(text, max(width - len(indent), 20)) or [""]:
                out.append([(style, indent + part + "\n")])

        def heading(text: str) -> None:
            if out:
                out.append([("", "\n")])
            out.append([("class:title", f" {text}\n")])

        def numbered(number: int, text: str) -> None:
            raw("", f"{number}. {text}")

        heading("Guide: understanding a trace")
        raw("class:dim",
            "A trace is the story of one command: what ran, in what order, "
            "what it called, and how long each part took. You do not need to "
            "read every view; start with the question you have.")
        heading("The loop, from the prompt")
        numbered(1, "F8 cycles tracing: off -> next command -> every command. "
                    "The status bar shows TRACE, SAMPLE or both, plus -NEXT while armed.")
        numbered(2, "Run the code. The recorder captures the command (or the target of "
                    "ptlens run). F7 opens the last trace.")
        numbered(3, "Read the Summary, then follow the view for the question you have "
                    "(the list below). Press ? again or Esc to close this guide.")
        heading("Choose a view by the question")
        key_for = {name: key for key, name in VIEW_KEYS.items()}
        for name in VIEWS:
            raw("", f"{key_for[name]:<2} {VIEW_TITLES.get(name, name.capitalize()):<10} "
                    f"{VIEW_SUMMARIES[name]}")
        heading("Flow at a glance")
        raw("", "A sequence diagram, not a timeline: vertical order is event order; "
                "horizontal position is only lifeline order. Solid arrows are calls/resumes, "
                "dashed arrows are returns/yields; the ▶ points at the receiver.")
        raw("", "Lifelines are objects, coroutines, tasks or the command. A turn separator "
                "means a driver (your kernel or asyncio's loop) started or resumed a task. "
                "┃ marks frames on the call stack; • is work inside one lifeline; ◆ is an "
                "attribute change.")
        raw("", "Hidden by default: library stubs (u) and trivial returns/echoes (r). "
                "Line rows are shown when they change an attribute; s shows all lines. "
                "C calls are shown when recorded and c toggles them. The status line above "
                "the rows always says how many rows are shown and what is hidden. "
                "Suppressed calls are hidden in Tree, Steps, Flow and Profile; Flow "
                "also drops lifelines left empty by suppression.")
        raw("", "Flow keys: j/k row; h/l or [ ] lifeline; f keep only rows touching the "
                "selected lifeline; e one lifeline per task vs per coroutine; n/N next/"
                "previous attribute change; C changes only; Enter opens the step. "
                "▸ marks the selected row; M opens the component map.")
        heading("Component map")
        raw("", "Press M in Flow for a left-to-right architecture map. Each box is a "
                "component (icon and name); arrows connect linked components, and their labels "
                "count calls, resumes, yields, returns, unwinds and raises in each direction. "
                "→ means parent to child and ← child to parent. Labels use short codes: "
                "c call, r resume, y yield, t return, u unwind, e raise; the map shows the "
                "icon and code legends at the top.")
        raw("", "The map uses the currently visible Flow rows, so filters, suppression, focus "
                "and replay shape it too. Extra links that would create a cycle are listed under "
                "Cross-links. Object boxes also show a state line: state/status when present, "
                "otherwise the most recently changed attribute. Outside replay this is the final "
                "state; during replay it follows the replay position.")
        raw("", "j/k scroll, h/l pan, g/G jumps to the ends, M returns to the sequence.")
        heading("Replaying a trace")
        raw("", "In Steps or Flow, P starts a replay from the selected row; Space also starts "
                "it. Space pauses and resumes, + / - change speed, and P stops replay. While "
                "replaying, Flow shows only rows and lifelines up to the replay position, so "
                "the diagram grows as the recorded events happen. Playback follows the "
                "recorded gaps with a small minimum per step so millisecond traces stay visible.")
        raw("", "When playback reaches the end, Space restarts it and P exits. Replay works "
                "on the current trace and on any trace loaded from history (H).")
        heading("Reading the numbers")
        raw("", "Total time includes calls it made and time spent waiting. Self time is "
                "only that function's own code and untraced library calls.")
        raw("", "The percentage on a row is that call's share of the whole trace. "
                "Highlighted gaps are time between recorded steps (over 5% of the run).")
        raw("", "Times are measured with tracing on, which slows Python. Compare calls "
                "inside one trace; do not compare them with an untraced run.")
        raw("", "If a name is unfamiliar, this guide ends with a glossary. The value "
                "pager (v) shows the full recorded value of a selected step.")
        heading("Keys")
        raw("", "Switch views: Tab / Shift-Tab, number keys 1-9 and 0, ! OS, @ C stacks, "
                "or V for a menu with descriptions.")
        raw("", "Move: j/k, g/G for top/bottom, Ctrl-D/U for half pages. Enter opens "
                "the selected step, line or call in the most useful place.")
        raw("", "Narrow: / filter, Esc clears it; . and , cycle event kinds; x suppresses "
                "a call now and for the next recording; i focuses a library module.")
        raw("", "Annotate and share: m shows marked steps; B bookmarks; a attaches a note; "
                ": jumps to a step/time/percent; H opens history; W writes HTML; J writes JSON.")
        raw("", "Cross-links: Ctrl-E opens the exception chain when this trace has one; "
                "S changes what the next recording collects; q closes the viewer.")
        heading("A good first pass")
        raw("", "- Summary: what happened, and where the time went.")
        raw("", "- 3 Steps: replay the exact order; select a step to see source, locals "
                "and stack.")
        raw("", "- 2 Tree: structure; 7 Profile: hotspots; 4 Flow: control between objects "
                "and tasks.")
        raw("", "- If you need more detail in the next run, press S and enable lines, "
                "C calls, bytecode, memory, OS audit or C stacks.")
        heading("Tips for learning")
        raw("", "Too much noise? Suppress a known call with x, or focus a library module "
                "with i. Flow hides library stubs by default (u shows them).")
        raw("", "A surprising hotspot is often a library call seen through a framework. "
                "Profile separates self time from total time; the C calls row shows "
                "builtins.")
        raw("", "A long gap usually means a call was hidden, a library function was not "
                "focused, or the code was waiting. Check Steps and Timeline.")
        heading("Glossary")
        for term, meaning in P.GLOSSARY:
            raw("", f"{term}: {meaning}")
        return out

    def _help_pane(self) -> StyleAndTextTuples:
        lines = self._help_lines()
        height = self._body_height()
        self.help_top = max(0, min(self.help_top, max(len(lines) - height, 0)))
        out: StyleAndTextTuples = []
        for line in lines[self.help_top : self.help_top + height]:
            out.extend(line)
        return out

    def _views_pane(self) -> StyleAndTextTuples:
        key_for = {name: key for key, name in VIEW_KEYS.items()}
        width = max(self._size().columns - 2, 40)
        height = max(self._body_height() - 3, 1)
        self.views_cursor = max(0, min(self.views_cursor, len(VIEWS) - 1))
        self.views_top = _ensure_visible(self.views_cursor, self.views_top, height)
        out: StyleAndTextTuples = [
            ("class:title", " Choose a view\n"),
            ("class:dim", " Pick by the question you have; Enter opens it. Esc closes.\n\n"),
        ]
        for i in range(self.views_top, min(self.views_top + height, len(VIEWS))):
            name = VIEWS[i]
            key = key_for[name]
            current = name == self.view
            selected = i == self.views_cursor
            marker = ">" if selected else ("*" if current else " ")
            title = VIEW_TITLES.get(name, name.capitalize())
            text = (f" {marker} {key:<2} {title:<10}  "
                    f"{fit(VIEW_SUMMARIES[name], max(width - 20, 10))}")
            style = "class:sel" if selected else ("class:name" if current else "")
            out.append((style, text + "\n"))
        return out

    # ===================================================== summary helpers

    def _plain(self, node: Node) -> str:
        return self.command if is_command(node) else P.function_name(node.name, node.kind)

    def _plain_call(self, node: Node) -> str:
        name = self._plain(node)
        if is_command(node) or " " in name:
            return name
        return f"{name}({node.args})"

    # =========================================================== summary

    def _summary_lines(self) -> list[StyleAndTextTuples]:
        t = self.trace
        nodes = t.nodes
        lines: list[StyleAndTextTuples] = []

        def heading(text: str) -> None:
            if lines:
                lines.append([])
            lines.append([("class:title", f" {text}")])

        def para(*fragments) -> None:
            lines.append([("", "   ")] + list(fragments))

        if not t.events:
            if t.sampling is not None:
                return self._sampling_summary()
            heading("Nothing was recorded")
            para(("", "The command did not run any traced Python code."))
            return lines

        root = nodes[t.roots[0]]
        heading("Result")
        if root.exception is not None:
            para(
                ("", f"Ran for {duration(self.span_ns)} and "),
                ("class:error.strong", f"failed with {root.exception}"),
                ("", "."),
            )
        else:
            result = root.result if root.result not in (None, "None") else None
            para(
                ("", f"Finished in {duration(self.span_ns)}"),
                ("", " and returned " if result else "."),
                ("class:value", result or ""),
                ("", "." if result else ""),
            )
        if t.truncated:
            para(("class:error", f"Recording stopped after {len(t.events)} steps; the rest of the run is missing."))

        # -- at a glance
        heading("At a glance")
        para(("class:dim", "Recorded: " + ", ".join(t.levels) + "."))
        if getattr(t, "rule_errors", 0):
            para(("class:dim", f"Rule expressions did not resolve in {t.rule_errors} frame(s); "
                  "those steps were skipped for that rule."))
        if t.sampling is not None:
            para(("class:wait", f"Also sampled stacks: {t.sampling.count} samples."))
        if t.stop_reason:
            para(("class:filter", f"Recording stopped: {t.stop_reason}."))
        marks = sum(1 for e in t.events if e.marks)
        if marks or self.bookmarks or self.notes:
            para(("class:mark",
                  f"{plural(marks, 'marked step')}, {len(self.bookmarks)} bookmarks, "
                  f"{len(self.notes)} notes."))
        if self.causality.edges:
            para(("class:wait", "Task wait graph: " + ", ".join(
                f"{e.source} → {e.target} ({duration(e.wait_ns)})"
                for e in self.causality.edges[:4]) + "."))
        if len(self.causality.chain) > 1:
            para(("class:wait", "Longest observed wait chain: "
                  + " → ".join(self.causality.chain)
                  + f" ({duration(self.causality.chain_ns)})."))
        if self.thread_waits:
            w = self.thread_waits[0]
            para(("class:wait", f"Thread wait observed: {w.waiter} in {w.function} "
                  f"for {duration(w.end_ns - w.start_ns)} while "
                  f"{', '.join(w.threads[:3])} ran {plural(w.events, 'step')}."))
        if self.compile_events:
            total_compile = sum(c.dur_ns for c in self.compile_events)
            para(("class:name", f"Bytecode generation: {plural(len(self.compile_events), 'compile')}, "
                  f"{duration(total_compile)}."))
        if self.os_all:
            audit_count = sum(1 for o in self.os_all if o.source == "audit")
            syscall_count = sum(1 for o in self.os_all if o.source == "syscall")
            para(("", f"OS events: {plural(audit_count, 'audit action')}, "
                      f"{plural(syscall_count, 'syscall')}."))
        if self.c_stack_profile is not None:
            leaf = self._top_c_frame()
            note = (f"; hottest leaf {leaf}" if leaf else "")
            para(("class:name", f"C stacks: {plural(len(self.c_samples), 'perf sample')}"
                  + (f" at {self.c_stack_profile.frequency} Hz" if self.c_stack_profile.frequency else "")
                  + note + "."))
        elif t.c_stack_error:
            para(("class:error", f"C stacks unavailable: {t.c_stack_error}"))
        if t.suppressed:
            listed = ", ".join(f"{p} ({plural(n, 'call')})" for p, n in t.suppressed.items())
            para(("class:hidden", f"Suppressed while recording: {listed}."))
        if self.hidden_nodes:
            para(("class:hidden", f"{plural(len(self.hidden_nodes), 'call')} hidden by suppression patterns (S to change)."))
        functions = [f for f in self.profile.functions if not f.pseudo]
        depth = max((len(e.stack) for e in t.events), default=0)
        para(("", f"{plural(len(nodes), 'call')} to {plural(len(functions), 'function')}, "
                  f"up to {depth} deep."))
        task_lanes = [lane for lane in self.lanes if lane.task]
        if task_lanes:
            names = [lane.plain for lane in task_lanes]
            overlapping = [
                a.plain
                for a in task_lanes
                if any(
                    a is not b and a.start_ns < b.end_ns and b.start_ns < a.end_ns
                    for b in task_lanes
                )
            ]
            text = f"{plural(len(task_lanes), 'asyncio task')} ran: {', '.join(names)}."
            if overlapping:
                text += f" {_join(overlapping)} were in progress at the same time, taking turns on the event loop."
            para(("", text))
        busy = self.span_ns - self.profile.waiting_ns
        if self.profile.waiting_ns:
            para(
                ("", "For "),
                ("class:wait", f"{duration(self.profile.waiting_ns)} ({percent(self.profile.waiting_ns, self.span_ns)})"),
                ("", " nothing could run: every task was waiting on a timer, I/O or another task. "
                     f"Code ran for {duration(busy)}."),
            )
        caught = [s for s in self.errors if s.caught_by is not None]
        escaped = [s for s in self.errors if s.caught_by is None]
        if self.errors:
            parts = []
            if caught:
                parts.append(f"{plural(len(caught), 'exception')} raised and caught")
            if escaped:
                parts.append(f"{plural(len(escaped), 'exception')} not caught")
            para(("class:error", "; ".join(parts) + "."), ("", " Details below."))

        # -- time
        heading("Where the time went")
        ranked = sorted(self.profile.functions, key=lambda f: f.self_ns, reverse=True)[:6]
        for f in ranked:
            if f.self_ns <= 0:
                continue
            style = "class:wait" if f.idle else ("class:dim" if f.pseudo else "class:name")
            lines.append([
                ("class:time", f"   {duration(f.self_ns):>10} {percent(f.self_ns, self.span_ns):>5}  "),
                (style, f.plain),
                ("class:dim", f"  {f.plain_location}" if f.plain_location else ""),
            ])
        lines.append([("class:dim", "   Own time only: time in a function's own code, not in traced functions it called.")])

        # -- bytecode generation cost
        if self.compile_events:
            heading("Bytecode generation")
            total_compile = sum(c.dur_ns for c in self.compile_events)
            overall = max(t.duration_ns, self.span_ns, 1)
            para(("", f"{plural(len(self.compile_events), 'compile')} took "
                      f"{duration(total_compile)} ({percent(total_compile, overall)} of the run), "
                      f"average {duration(total_compile // len(self.compile_events))}."))
            for c in self.compile_events[:6]:
                outcome = f"  failed: {c.failed}" if c.failed else ""
                lines.append([
                    ("class:time", f"   {duration(c.dur_ns):>10}  "),
                    ("class:name", fit(c.source_preview or "(no preview)", 38)),
                    ("class:dim", f"  {c.filename} [{c.mode}] "
                                  f"{c.source_chars} chars → {c.bytecode_size} B bytecode"),
                    ("class:error", outcome),
                ])
            if len(self.compile_events) > 6:
                lines.append([("class:dim", f"   ... {len(self.compile_events) - 6} more compilations")])
            lines.append([("class:dim", "   Compilation happens in CPython's compiler; it is not a traced "
                                         "Python call, so it is listed separately from the profile.")])

        # -- errors
        if self.errors:
            heading("Errors")
            for s in self.errors[:10]:
                origin = nodes[s.origin]
                where = P.place(origin.filename, self._fail_line(origin.id))
                frag: StyleAndTextTuples = [
                    ("class:name", self._plain(origin)),
                    ("", " raised "),
                    ("class:error", origin.exception or ""),
                    ("class:dim", f" ({where})"),
                ]
                if s.caught_by is not None:
                    frag.append(("", f". Caught by {self._plain(nodes[s.caught_by])}."))
                else:
                    frag.append(("class:error.strong", ". Not caught, so the command stopped."))
                para(*frag)

        # -- outline
        heading("What ran")
        outline: list[StyleAndTextTuples] = []
        for child in root.children:
            self._outline(child, 0, outline)
        for other_root in t.roots[1:]:  # tasks started outside any traced call
            self._outline(other_root, 0, outline)
        shown = outline[:40]
        lines.extend(shown)
        if len(outline) > len(shown):
            lines.append([("class:dim", f"   ... {len(outline) - len(shown)} more lines; press 2 for the full tree.")])
        if not outline:
            para(("class:dim", "The command called no traced functions."))

        lines.append([])
        lines.append([("class:dim",
                       " Go deeper: 2 tree, 3 steps, 4 flow, 6 timeline, 7 profile, "
                       "8 source, 9 memory, 0 flame, ! OS, @ C stacks.")])
        lines.append([("class:dim",
                       " Press ? for the guide to what each view answers; V opens a view menu.")])
        return lines

    def _fail_line(self, node_id: int) -> int | None:
        for i in self.node_events[node_id]:
            e = self.trace.events[i]
            if e.kind in ("raise", "unwind"):
                return e.lines[-1] if e.lines else None
        return None

    def _outline(self, node_id: int, depth: int, out: list[StyleAndTextTuples], max_depth: int = 3) -> None:
        nodes = self.trace.nodes
        node = nodes[node_id]
        indent = "   " + "  " * depth
        line: StyleAndTextTuples = [("", indent), ("class:name", self._plain_call(node))]
        if node.parent is None and node.task:
            line.append(("class:dim", f"  as task {node.task}"))
        line.append(("class:time", f"  {duration(node.duration_ns)}"))
        line.extend(self._plain_outcome(node))
        out.append(line)
        if depth + 1 >= max_depth:
            if node.children:
                out.append([("class:dim", f"{indent}  ... {plural(len(node.children), 'more call')}")])
            return
        children = node.children
        i = 0
        while i < len(children):
            # Merge runs of 3+ consecutive calls to the same function.
            j = i
            name = nodes[children[i]].name
            while j + 1 < len(children) and nodes[children[j + 1]].name == name:
                j += 1
            if j - i + 1 >= 3:
                group = [nodes[c] for c in children[i : j + 1]]
                total = sum(g.duration_ns or 0 for g in group)
                failed = sum(1 for g in group if g.exception)
                note = f", {failed} failed" if failed else ""
                out.append([
                    ("", indent + "  "),
                    ("class:name", self._plain(group[0])),
                    ("", f" called {len(group)} times"),
                    ("class:time", f"  {duration(total)} in total{note}"),
                ])
            else:
                for c in children[i : j + 1]:
                    self._outline(c, depth + 1, out, max_depth)
            i = j + 1

    def _plain_outcome(self, node: Node) -> StyleAndTextTuples:
        if node.exception is not None:
            out: StyleAndTextTuples = [("class:error", f"  failed: {node.exception}")]
            parent = self.trace.nodes[node.parent] if node.parent is not None else None
            if parent is not None and parent.exception != node.exception:
                out.append(("class:dim", f", caught by {self._plain(parent)}"))
            return out
        out: StyleAndTextTuples = []
        if node.kind in ("generator", "async generator") and node.suspensions:
            out.append(("class:value", f"  yielded {node.suspensions} values"))
        elif node.result is not None and node.result != "None":
            out.append(("", "  returned "))
            out.append(("class:value", node.result))
        if node.is_async and node.suspensions:
            out.append(("class:wait", f"  paused {plural(node.suspensions, 'time')}"))
        if node.end_ns is None:
            out.append(("class:dim", "  (still running when recording ended)"))
        return out


    # ============================================================== tree

    def _expand_to_depth(self, node_id: int, depth: int) -> None:
        stack = [(node_id, 0)]
        nodes = self.trace.nodes
        while stack:
            nid, d = stack.pop()
            if d < depth and nodes[nid].children:
                self.expanded.add(nid)
                stack.extend((c, d + 1) for c in nodes[nid].children)

    def _rebuild_tree_rows(self) -> None:
        rows: list[tuple[int, int]] = []
        nodes = self.trace.nodes
        keep = self.tree_keep
        hidden = self.hidden_nodes
        stack = [(r, 0) for r in reversed(self.trace.roots)
                 if (keep is None or r in keep) and r not in hidden]
        while stack:
            nid, depth = stack.pop()
            rows.append((nid, depth))
            if nid in self.expanded:
                stack.extend(
                    (c, depth + 1)
                    for c in reversed(nodes[nid].children)
                    if (keep is None or c in keep) and c not in hidden
                )
        self.tree_rows = rows

    def _outcome(self, node: Node) -> StyleAndTextTuples:
        """Outcome column for the Tree, in Python's own terms."""
        out: StyleAndTextTuples = []
        if getattr(node, "stub", False):
            out.append(("class:dim", "lib  "))
        if node.exception is not None:
            out.append(("class:error", f"! {node.exception}"))
            parent = self.trace.nodes[node.parent] if node.parent is not None else None
            if parent is not None and parent.exception != node.exception:
                out.append(("class:dim", f"  caught in {parent.name}"))
        elif node.end_ns is None:
            out.append(("class:dim", "(unfinished)"))
        elif node.kind in ("generator", "async generator"):
            out.append(("class:value", f"{node.suspensions} yields"))
        elif node.result is not None:
            out.append(("class:value", f"= {node.result}"))
        if node.is_async and node.suspensions:
            out.append(("class:wait", f"  {plural(node.suspensions, 'await')}"))
        return out

    def _tree_lines(self) -> StyleAndTextTuples:
        height = self._body_height() - 1
        self.tree_top = _ensure_visible(self.tree_cursor, self.tree_top, height)
        nodes = self.trace.nodes
        width = self._left_width()
        visible = self.tree_rows[self.tree_top : self.tree_top + height]
        longest = max((2 * d + 2 + len(real_call(nodes[n])) for n, d in visible), default=4)
        name_w = min(max(longest, 6), max(int((width - 33) * 0.7), 16))
        out: StyleAndTextTuples = [
            ("class:colhead", f" {'total':>9} {'self':>9}  {'share':<8}  {fit('call', name_w)}  outcome".ljust(width)),
            ("", "\n"),
        ]
        span = max(self.span_ns, 1)
        for row in range(self.tree_top, min(self.tree_top + height, len(self.tree_rows))):
            nid, depth = self.tree_rows[row]
            node = nodes[nid]
            marker = ("- " if nid in self.expanded else "+ ") if node.children else "  "
            label = "│ " * depth + marker + real_call(node)
            matched = self.filter_text and self._matches(node.name, node.args)
            line: StyleAndTextTuples = [
                ("class:time", f" {duration(node.duration_ns):>9} {duration(self.profile.node_self_ns[nid]):>9}  "),
                ("class:bar", bar((node.duration_ns or 0) / span, 8)),
                ("", "  "),
                ("class:filter" if matched else "class:name", fit(label, name_w)),
                ("", "  "),
            ]
            line.extend(self._outcome(node))
            if row == self.tree_cursor:
                line = [(f"{style} class:sel", text) for style, text in line]
            out.extend(line)
            out.append(("", "\n"))
        if not self.tree_rows:
            out.append(("class:dim", "  no calls match the filter\n"))
        return out

    def _selected_node(self) -> Node | None:
        if not self.tree_rows:
            return None
        return self.trace.nodes[self.tree_rows[self.tree_cursor][0]]

    @staticmethod
    def _kv(out: StyleAndTextTuples, key: str, *value: tuple[str, str]) -> None:
        out.append(("class:label", f"  {key:<12}"))
        out.extend(value)
        out.append(("", "\n"))

    def _node_details(self) -> StyleAndTextTuples:
        node = self._selected_node()
        if node is None:
            return []
        nodes = self.trace.nodes
        out: StyleAndTextTuples = [("class:title", f" {real_call(node)}\n\n")]
        kv = lambda k, *v: self._kv(out, k, *v)  # noqa: E731
        kv("defined at", ("", real_loc(node.filename, node.firstlineno)))
        kv("kind", ("", node.kind + (" (library stub; i focuses its module)"
                                        if getattr(node, "stub", False) else "")))
        if node.parent is not None:
            kv("caller", ("class:name", nodes[node.parent].name))
        if node.task:
            kv("task", ("", node.task))
        kv("total", ("", duration(node.duration_ns)), ("class:dim", "  wall clock, includes awaits"))
        kv("self", ("", duration(self.profile.node_self_ns[node.id])),
           ("class:dim", "  excluding traced calls"))
        if node.exception is not None:
            parent = nodes[node.parent] if node.parent is not None else None
            caught = parent is not None and parent.exception != node.exception
            kv("raised", ("class:error", node.exception),
               ("class:dim", f"  caught in {parent.name}" if caught else "  not caught here"))
        elif node.result is not None:
            kv("returned", ("class:value", node.result))
        if node.suspensions:
            waits: list[str] = []
            for i in self.node_events[node.id]:
                e = self.trace.events[i]
                if e.kind == "yield" and e.value not in waits:
                    waits.append(e.value)
            label = "awaited" if node.is_async else "yielded"
            kv(label, ("", f"{node.suspensions}x  "), ("class:wait", ", ".join(waits[:3])))
        if node.children:
            counts: dict[str, int] = {}
            for c in node.children:
                counts[nodes[c].name] = counts.get(nodes[c].name, 0) + 1
            listed = ", ".join(f"{n} x{c}" if c > 1 else n for n, c in list(counts.items())[:5])
            kv("calls", ("", f"{len(node.children)}: {listed}"))

        c_counts: dict[str, int] = {}
        for i in self.node_events[node.id]:
            e = self.trace.events[i]
            if e.kind == "ccall":
                name = e.value.split("  on ", 1)[0].split("(", 1)[0]
                c_counts[name] = c_counts.get(name, 0) + 1
        if c_counts:
            listed = ", ".join(f"{n} x{c}" if c > 1 else n for n, c in list(c_counts.items())[:6])
            kv("C calls", ("class:kind.ccall", listed))

        out.append(("", "\n"))
        out.append(("class:title", " Steps of this call\n"))
        width = max(self._size().columns - self._left_width() - 2, 20)
        limit = max(self._body_height() - 16, 3)
        ids = self.node_events[node.id]
        for i in ids[:limit]:
            e = self.trace.events[i]
            out.append(("class:dim", f"  {i + 1:>5} {self._at(e.t_ns):>9}  "))
            out.append((f"class:kind.{e.kind}", f"{e.kind:<7}"))
            out.extend(self._value_fragments(e, width - 26))
            out.append(("", "\n"))
        if len(ids) > limit:
            out.append(("class:dim", f"  ... {len(ids) - limit} more; Enter to step through\n"))
        return out

    # ============================================================= steps

    def _at(self, t_ns: int) -> str:
        delta = t_ns - self.start_ns
        return "+0 ms" if delta == 0 else "+" + duration(delta)

    def _value_fragments(self, e: Event, width: int) -> StyleAndTextTuples:
        nodes = self.trace.nodes
        if e.kind == "call":
            return [("", fit(f"({e.value})", width).rstrip())]
        if e.kind == "return":
            return [("class:value", fit(e.value, width).rstrip())]
        if e.kind == "yield":
            return [("class:wait" if nodes[e.node].is_async else "class:value", fit(e.value, width).rstrip())]
        if e.kind == "raise":
            src = f"  from {nodes[e.origin].name}" if e.origin is not None else ""
            text = fit(e.value + src, width).rstrip()
            main = text[: len(e.value)]
            return [("class:error", main), ("class:dim", text[len(e.value):])]
        if e.kind == "unwind":
            return [("class:error.strong", fit(e.value, width).rstrip())]
        if e.kind == "ccall":
            dur = f"  {duration(e.dur_ns)}" if e.dur_ns is not None else ""
            return [("class:kind.ccall", fit(e.value, max(width - len(dur), 8)).rstrip()), ("class:time", dur)]
        if e.kind == "line":
            return [("class:kind.line", fit(f"{e.lines[-1] if e.lines else ''}: {e.value}", width).rstrip())]
        if e.kind == "op":
            return [("class:kind.op", fit(f"{e.offset:>4} {e.value}", width).rstrip())]
        return []

    def _step_columns(self) -> tuple[int, int]:
        """Widths of the function and value columns for the current pane."""
        width = self._left_width()
        fixed = 6 + 10 + 9 + 8 + (11 if self.multi_task else 0) + 2
        rest = max(width - fixed, 20)
        func_w = min(max(self.max_step_label + 1, 9), int(rest * 0.65))
        return func_w, rest - func_w - 1

    def _step_lines(self) -> StyleAndTextTuples:
        height = self._body_height() - 1
        self.step_top = _ensure_visible(self.step_cursor, self.step_top, height)
        events, nodes = self.trace.events, self.trace.nodes
        func_w, value_w = self._step_columns()
        task_col = f"{'task':<10} " if self.multi_task else ""
        out: StyleAndTextTuples = [
            ("class:colhead", f" {'#':>5} {'time':>9} {'gap':>8}  {'event':<7}{task_col}"
                              f"{fit('function', func_w)} value".ljust(self._left_width())),
            ("", "\n"),
        ]
        for r in range(self.step_top, min(self.step_top + height, len(self.step_ids))):
            i = self.step_ids[r]
            e = events[i]
            gap = self.gap_ns[i]
            label = "│ " * (len(e.stack) - 1) + nodes[e.node].name
            line: StyleAndTextTuples = [
                ("class:dim", f" {i + 1:>5} "),
                ("class:time", f"{self._at(e.t_ns):>9} "),
                ("class:slow" if gap >= self.slow_gap_ns else "class:time", f"{duration(gap) if i else '':>8}  "),
                (f"class:kind.{e.kind}", f"{e.kind:<7}"),
            ]
            if self.multi_task:
                line.append(("class:dim", fit(e.task or "-", 10) + " "))
            line.append(("class:name", fit(label, func_w) + " "))
            line.extend(self._value_fragments(e, value_w))
            if r == self.step_cursor:
                line = [(f"{style} class:sel", text) for style, text in line]
            out.extend(line)
            out.append(("", "\n"))
        if not self.step_ids:
            out.append(("class:dim", "  no steps match the filter\n"))
        return out

    def _step_details(self) -> StyleAndTextTuples:
        if not self.step_ids:
            return []
        t = self.trace
        i = self.step_ids[self.step_cursor]
        e = t.events[i]
        node = t.nodes[e.node]
        line_no = e.lines[-1] if e.lines else 0
        width = max(self._size().columns - self._left_width() - 2, 20)
        out: StyleAndTextTuples = [
            ("class:title", f" Step {i + 1}"),
            ("class:dim", f" of {len(t.events)}   "),
            (f"class:kind.{e.kind}", e.kind),
            ("class:dim", f"   {self._at(e.t_ns)}"),
        ]
        if i:
            gap = self.gap_ns[i]
            out.append(("class:slow" if gap >= self.slow_gap_ns else "class:dim", f"  gap {duration(gap)}"))
        out.append(("", "\n"))
        out.append(("class:name", f" {node.name}"))
        out.append(("class:dim", f"  {real_loc(node.filename, line_no)}"))
        if e.task:
            out.append(("class:dim", f"  task {e.task}"))
        if e.thread:
            out.append(("class:dim", f"  thread {e.thread}"))
        out.append(("", "\n "))
        out.extend(self._value_fragments(e, width - 2) or [("class:dim", "(no value)")])
        out.append(("", "\n\n"))

        # Source
        lines = linecache.getlines(node.filename)
        if lines and line_no > 0:
            out.append(("class:title", " Source\n"))
            lo, hi = max(line_no - 2, 1), min(line_no + 2, len(lines))
            num_w = len(str(hi))
            for n in range(lo, hi + 1):
                text = lines[n - 1].rstrip("\n")
                style = "class:current" if n == line_no else "class:dim"
                out.append((style, f"  {n:>{num_w}}  {text}\n"))
            out.append(("", "\n"))

        # Bytecode of the current line (always available from the code object)
        out.extend(self._bytecode_section(node, line_no, e.offset, width))

        # Stack
        out.append(("class:title", " Stack"))
        out.append(("class:dim", "  innermost last\n"))
        name_w = min(max((len(t.nodes[n].name) for n in e.stack), default=4), 28)
        for nid, ln in zip(e.stack, e.lines):
            frame = t.nodes[nid]
            here = nid == e.node
            out.append(("class:current" if here else "", f"  {'*' if here else ' '} {fit(frame.name, name_w)}"))
            out.append(("class:dim", f"  {real_loc(frame.filename, ln)}\n"))
        out.append(("", "\n"))

        # Locals, with changes since this call's previous step
        prev = self.prev_same_call[i]
        before = dict(t.events[prev].locals) if prev >= 0 else {}
        out.append(("class:title", " Locals"))
        out.append(("class:dim", "  * changed since this call's previous step\n" if prev >= 0 else "\n"))
        if e.locals:
            name_w = min(max(len(n) for n, _ in e.locals), 16)
            for name, value in e.locals:
                changed = prev >= 0 and before.get(name) != value
                out.append(("class:changed" if changed else "", f"  {'*' if changed else ' '} {name:<{name_w}} = "))
                out.append(("class:changed" if changed else "class:value", fit(value, max(width - name_w - 8, 10)).rstrip() + "\n"))
                if changed and name in before:
                    out.append(("class:dim", f"    {'':<{name_w}}   was {fit(before[name], max(width - name_w - 12, 10)).rstrip()}\n"))
        else:
            out.append(("class:dim", "    none\n"))

        # Tasks
        snap = bisect_right(self.snapshot_at, i) - 1
        if snap >= 0:
            at = self.snapshot_at[snap]
            out.append(("", "\n"))
            out.append(("class:title", " Tasks"))
            out.append(("class:dim", f"  as of step {at + 1}\n"))
            for st in t.events[at].tasks or ():
                out.extend(self._task_row(st, width))
                out.append(("", "\n"))
        return out

    def _bytecode_section(self, node: Node, line_no: int, offset: int, width: int) -> StyleAndTextTuples:
        code = node.code
        if code is None or line_no <= 0:
            return []
        cache = self._dis_cache
        instructions = cache.get(code)
        if instructions is None:
            try:
                instructions = cache[code] = list(dis.get_instructions(code))
            except Exception:
                instructions = cache[code] = []
        mine = [ins for ins in instructions
                if getattr(ins.positions, "lineno", None) == line_no and ins.opname != "CACHE"]
        if not mine:
            return []
        out: StyleAndTextTuples = [("class:title", " Bytecode"),
                                   ("class:dim", f"  line {line_no}"
                                    + ("" if offset >= 0 else ", record bytecode to step through it") + "\n")]
        if offset >= 0:  # keep the current instruction in view
            k = next((j for j, ins in enumerate(mine) if ins.offset == offset), 0)
            start = max(0, min(k - 4, len(mine) - 9))
        else:
            start = 0
        shown = mine[start : start + 9]
        for ins in shown:
            here = ins.offset == offset
            text = f"  {'*' if here else ' '}{ins.offset:>5} {ins.opname:<22} {ins.argrepr}"
            out.append(("class:current" if here else "class:kind.op", fit(text, width - 1).rstrip() + "\n"))
        if len(mine) > len(shown):
            out.append(("class:dim", f"   ... {len(mine) - len(shown)} more\n"))
        out.append(("", "\n"))
        return out

    @staticmethod
    def _task_row(st: TaskState, width: int) -> StyleAndTextTuples:
        style = {"running": "class:running", "waiting": "class:wait"}.get(st.state, "class:dim")
        chain = " / ".join(st.coroutines)
        rest = max(width - 26, 10)
        text = chain + (f"  on {st.waiting_on}" if st.waiting_on else "")
        return [
            ("class:name", f"  {fit(st.name, 12)}"),
            (style, f"{st.state:<12}"),
            ("", fit(text, rest).rstrip()),
        ]

    def _goto_event(self, index: int) -> None:
        if self.filter_text and index not in self.step_ids:
            self.filter_text = ""
            self._apply_filter()
        if self.step_ids:
            self.step_cursor = max(bisect_right(self.step_ids, index) - 1, 0)

    def _find_event(self, predicate, direction: int) -> None:
        r = self.step_cursor + direction
        events = self.trace.events
        while 0 <= r < len(self.step_ids):
            if predicate(events[self.step_ids[r]]):
                self.step_cursor = r
                return
            r += direction

    # ========================================================== timeline

    def _timeline_lines(self) -> StyleAndTextTuples:
        if not self.lanes:
            return []
        width = self._left_width()
        task_w = min(max([len("task")] + [len(lane.task or "-") for lane in self.lanes]), 14)
        coro_w = min(max([len("coroutine")] + [len(lane.coroutine) for lane in self.lanes]), 24)
        thread_w = min(max([len("thread")] + [len(lane.thread or "-") for lane in self.lanes]), 14)
        if not self.multi_thread:
            thread_w = 0
        bar_w = max(width - task_w - coro_w - thread_w - 7, 10)
        span = max(self.span_ns, 1)

        def col(ns: int) -> int:
            return min(int((ns - self.start_ns) * (bar_w - 1) / span), bar_w - 1)

        ticks = [" "] * bar_w
        labels = [(0, "0"), (bar_w // 2, duration(self.span_ns // 2)), (bar_w - 1, duration(self.span_ns))]
        ruler = list(" " * bar_w)
        for pos, text in labels:
            start = min(max(pos - len(text) // 2, 0), bar_w - len(text))
            ruler[start : start + len(text)] = text
            ticks[pos] = "╵"
        head = f" {fit('task', task_w)}  {fit('coroutine', coro_w)}  "
        if self.multi_thread:
            head += f"{fit('thread', thread_w)}  "
        out: StyleAndTextTuples = [
            ("class:colhead", head.ljust(task_w + coro_w + thread_w + 7)),
            ("class:dim", "".join(ruler) + "\n"),
            ("", " " * (task_w + coro_w + thread_w + 7)),
            ("class:dim", "".join(ticks) + "\n"),
        ]
        height = self._body_height() - 5
        top = _ensure_visible(self.lane_cursor, 0, height)
        for li in range(top, min(top + height, len(self.lanes))):
            lane = self.lanes[li]
            cells = [" "] * bar_w
            styles = [""] * bar_w
            for c in range(col(lane.start_ns), col(lane.end_ns) + 1):
                cells[c], styles[c] = "·", "class:dim"
            for ri, run in enumerate(lane.runs):
                selected = li == self.lane_cursor and ri == self.run_cursor
                for c in range(col(run.start_ns), col(run.end_ns) + 1):
                    cells[c], styles[c] = "█", ("class:current" if selected else "class:running")
            head_style = "class:sel" if li == self.lane_cursor else "class:name"
            label = f" {fit(lane.task or '-', task_w)}  {fit(lane.coroutine, coro_w)}  "
            if self.multi_thread:
                label += f"{fit(lane.thread or '-', thread_w)}  "
            out.append((head_style, label))
            run_style, text = styles[0], cells[0]
            for c in range(1, bar_w):
                if styles[c] == run_style:
                    text += cells[c]
                else:
                    out.append((run_style, text))
                    run_style, text = styles[c], cells[c]
            out.append((run_style, text))
            out.append(("", "\n"))
        out.append(("", "\n"))
        out.append(("class:running", " █"))
        out.append(("class:dim", " running  · waiting  "))
        out.append(("class:current", "█"))
        out.append(("class:dim", " selected run\n"))
        return out

    def _lane_details(self) -> StyleAndTextTuples:
        if not self.lanes:
            return []
        lane = self.lanes[self.lane_cursor]
        alive = lane.end_ns - lane.start_ns
        running = lane.running_ns
        out: StyleAndTextTuples = [("class:title", f" {lane.task or '(no task)'}"),
                                   ("class:dim", f"  {lane.coroutine}\n\n")]
        kv = lambda k, *v: self._kv(out, k, *v)  # noqa: E731
        if lane.thread:
            kv("thread", ("", lane.thread))
        kv("alive", ("", f"{self._at(lane.start_ns)} to {self._at(lane.end_ns)}"))
        kv("running", ("class:running", duration(running)), ("class:dim", f"  {percent(running, max(alive, 1))}"))
        kv("waiting", ("class:wait", duration(alive - running)), ("class:dim", f"  {percent(alive - running, max(alive, 1))}"))
        kv("runs", ("", str(len(lane.runs))))
        involving = [e for e in self.causality.edges
                     if e.source == lane.task or e.target == lane.task]
        if involving:
            kv("waits", ("class:wait", ", ".join(
                f"{e.source} → {e.target}" for e in involving[:3])))
        if len(self.causality.chain) > 1 and lane.task in self.causality.chain:
            kv("chain", ("class:wait", " → ".join(self.causality.chain)))
        out.append(("", "\n"))
        width = max(self._size().columns - self._left_width() - 2, 20)
        out.append(("class:colhead", f"  {'start':>9} {'ran':>9} {'then waited':>12}  waiting on".ljust(width - 1)))
        out.append(("", "\n"))
        room = max(self._body_height() - 10, 3)
        start = _ensure_visible(self.run_cursor, 0, room)
        for ri in range(start, min(start + room, len(lane.runs))):
            run = lane.runs[ri]
            waited = (lane.runs[ri + 1].start_ns - run.end_ns) if ri + 1 < len(lane.runs) else None
            sel = " class:sel" if ri == self.run_cursor else ""
            out.append((f"class:time{sel}", f"  {self._at(run.start_ns):>9} "))
            out.append((sel.strip(), f"{duration(run.end_ns - run.start_ns):>9} "))
            out.append((f"class:wait{sel}", f"{duration(waited) if waited is not None else '':>12}  "))
            out.append((f"class:dim{sel}", fit(run.waits_on, max(width - 37, 8)).rstrip()))
            out.append(("", "\n"))
        if lane.task:
            other = []
            for candidate in self.lanes:
                if candidate is lane or not candidate.task:
                    continue
                if candidate.start_ns < lane.end_ns and lane.start_ns < candidate.end_ns:
                    other.append(candidate.task)
            if other:
                out.append(("", "\n"))
                out.append(("class:title", " Overlapped with\n"))
                out.append(("class:dim", "  " + fit(", ".join(sorted(set(other))), width - 2).rstrip() + "\n"))
                out.append(("class:dim", "  these tasks were in progress during this lane's lifetime\n"))
        waits = [w for w in self.thread_waits if w.waiter == lane.thread]
        if waits:
            out.append(("", "\n"))
            out.append(("class:title", " Observed blocking calls\n"))
            for w in waits[:6]:
                out.append(("class:wait", f"  {fit(w.function, 24)} {duration(w.end_ns - w.start_ns):>9}"))
                out.append(("class:dim", f" while {', '.join(w.threads[:3])} ran {plural(w.events, 'step')}\n"))
        return out

    # =========================================================== profile

    def _sort_profile(self) -> None:  # noqa: D401
        key = {
            "self": lambda f: f.self_ns,
            "total": lambda f: f.total_ns,
            "calls": lambda f: f.calls,
        }[self.profile_sort]
        self.profile_rows.sort(key=key, reverse=True)

    def _profile_lines(self) -> StyleAndTextTuples:
        span = max(self.span_ns, 1)
        width = self._left_width()
        rows = self.profile_rows
        fixed = 1 + 10 + 7 + 6 + 10 + 7 + 2
        loc_w = min(max([len("defined")] + [len(f.location) for f in rows]), 16)
        name_w = min(max([len("function")] + [len(f.name) for f in rows]), max(width - fixed - loc_w - 2, 12))
        out: StyleAndTextTuples = []
        if self.compile_events:
            total_compile = sum(c.dur_ns for c in self.compile_events)
            out.append(("class:dim",
                        f" bytecode generation: {plural(len(self.compile_events), 'compile')}, "
                        f"{duration(total_compile)} total (see Summary)\n"))
        out.append(("class:colhead", f" {'self':>9} {'self %':>13} {'total':>9} {'calls':>6}  "
                                      f"{fit('function', name_w)}  {'defined'}".ljust(width)))
        out.append(("", "\n"))
        height = self._body_height() - 1 - (1 if self.compile_events else 0)
        self.profile_top = _ensure_visible(self.profile_cursor, self.profile_top, height)
        for i in range(self.profile_top, min(self.profile_top + height, len(rows))):
            f = rows[i]
            name_style = "class:wait" if f.idle else ("class:dim" if f.pseudo else "class:name")
            line: StyleAndTextTuples = [
                ("", f" {duration(f.self_ns):>9} "),
                ("class:bar", bar(f.self_ns / span, 7)),
                ("class:dim", f"{percent(f.self_ns, span):>5} "),
                ("", f"{duration(f.total_ns) if not f.pseudo else '':>9} {f.calls or '':>6}  "),
                (name_style, fit(f.name, name_w)),
                ("class:dim", f"  {fit(f.location, loc_w).rstrip()}" if f.location else ""),
            ]
            if i == self.profile_cursor:
                line = [(f"{st} class:sel", tx) for st, tx in line]
            out.extend(line)
            out.append(("", "\n"))
        if not rows:
            out.append(("class:dim", "  no functions match the filter\n"))
        return out

    def _function_details(self) -> StyleAndTextTuples:
        rows = self.profile_rows
        if not rows:
            return []
        f = rows[self.profile_cursor]
        out: StyleAndTextTuples = [("class:title", f" {f.name}\n\n")]
        if f.pseudo:
            text = (
                " Every traced coroutine was suspended: the event loop was waiting\n"
                " on timers or I/O, or running untraced code." if f.idle else
                " No traced frame was on the stack: library code called directly\n"
                " from the command."
            )
            out.append(("", text + "\n"))
            return out
        kv = lambda k, *v: self._kv(out, k, *v)  # noqa: E731
        kv("defined at", ("", f.location))
        kv("calls", ("", str(f.calls)))
        kv("self", ("", duration(f.self_ns)), ("class:dim", f"  {percent(f.self_ns, max(self.span_ns, 1))} of the run"))
        kv("total", ("", duration(f.total_ns)), ("class:dim", "  including traced calls"))
        if f.calls > 1:
            kv("average", ("", duration(f.total_ns // f.calls)), ("class:dim", "  total per call"))
        out.append(("", "\n"))
        width = max(self._size().columns - self._left_width() - 2, 20)
        out.append(("class:colhead", f"  {'wall':>9}  {'call':<{max(width - 30, 10)}} outcome".ljust(width - 1)))
        out.append(("", "\n"))
        nodes = sorted((self.trace.nodes[n] for n in f.nodes), key=lambda n: n.duration_ns or 0, reverse=True)
        for node in nodes[: max(self._body_height() - 12, 3)]:
            out.append(("class:time", f"  {duration(node.duration_ns):>9}  "))
            out.append(("class:name", fit(real_call(node), max(width - 30, 10)) + " "))
            out.extend(self._outcome(node))
            out.append(("", "\n"))
        return out


    # ========================================================== source view

    def _source_set_file(self, filename: str) -> None:
        if filename in self.source_files:
            self.source_file_index = self.source_files.index(filename)
            self.source_file = filename
            self.source_cursor = 0
            self.source_top = 0

    def _source_cycle(self, delta: int) -> None:
        if not self.source_files:
            return
        self.source_file_index = (self.source_file_index + delta) % len(self.source_files)
        self.source_file = self.source_files[self.source_file_index]
        self.source_cursor = 0
        self.source_top = 0

    def _source_events_at_line(self) -> list[int]:
        line = self.source_cursor + 1
        out = []
        for i, e in enumerate(self.trace.events):
            node = self.trace.nodes[e.node]
            if node.filename == self.source_file and (e.lines[-1] if e.lines else 0) == line:
                out.append(i)
        return out

    def _source_pane(self) -> StyleAndTextTuples:
        if not self.source_files:
            return [("class:dim", " No source files were found for this trace.\n")]
        lines, lexed = self._source_lines(self.source_file)
        stats = self._line_stats(self.source_file)
        height = self._body_height() - 1
        total = len(lines)
        self.source_cursor = max(0, min(self.source_cursor, max(total - 1, 0)))
        self.source_top = _ensure_visible(self.source_cursor, self.source_top, height)
        width = self._left_width()
        name = real_loc(self.source_file)
        out: StyleAndTextTuples = [
            ("class:colhead", f" {fit(name, max(width - 24, 12))} {self.source_file_index + 1}/{len(self.source_files)}  [ ] file\n"),
            ("class:colhead", f" {'line':>5} {'hits':>5} {'time':>9}    code".ljust(width) + "\n"),
        ]
        num_w = len(str(total))
        for row in range(self.source_top, min(self.source_top + height - 1, total)):
            lineno = row + 1
            stat = stats.get(lineno)
            selected = row == self.source_cursor
            frags: StyleAndTextTuples = [
                ("class:name" if selected else "class:dim", f" {lineno:>{num_w}} "),
            ]
            if stat:
                frags += [("class:name", f"{stat[0]:>5}")]
                frags += [("class:time", f" {duration(stat[1]):>9} ")]
            else:
                frags += [("class:dim", f"{'':>5} {'':>10}")]
            mark = "★" if stat and stat[3] else " "
            frags.append(("class:mark", mark + " "))
            if selected:
                frags.append(("class:sel", " "))
            code_frags = lexed[lineno - 1] if lineno - 1 < len(lexed) else []
            if not code_frags:
                code_frags = [("", lines[lineno - 1])]
            if selected:
                matched = self.filter_text and self._matches(lines[lineno - 1])
                frags.append(("class:filter" if matched else "class:sel", ""))
            for style, text in code_frags:
                if selected and style:
                    style = style + " class:sel"
                frags.append((style, text))
            if selected:
                frags = [(f"{style} class:sel" if "class:sel" not in style else style, text)
                         for style, text in frags]
            out.extend(frags)
            out.append(("", "\n"))
        return out

    def _source_details(self) -> StyleAndTextTuples:
        if not self.source_files:
            return []
        line = self.source_cursor + 1
        lines, _ = self._source_lines(self.source_file)
        stat = self._line_stats(self.source_file).get(line)
        events = self._source_events_at_line()
        out: StyleAndTextTuples = [
            ("class:title", f" {real_loc(self.source_file, line)}\n"),
        ]
        if 0 < line <= len(lines):
            out.append(("class:current", f"  {lines[line - 1]}\n"))
        if stat:
            self._kv(out, "last step", ("", f"{stat[2] + 1} of {len(self.trace.events)}"))
            out.append(("class:label", "  hits/time   "))
            out.append(("", f"{stat[0]} step(s), {duration(stat[1])} on this line\n"))
        else:
            out.append(("class:dim", "  no recorded step on this line\n"))
        if events:
            out.append(("", "\n"))
            out.append(("class:title", " Steps on this line\n"))
            for i in events[:max(self._body_height() - 12, 3)]:
                e = self.trace.events[i]
                node = self.trace.nodes[e.node]
                out.append(("class:dim", f"  {i + 1:>5} {e.kind:<7}"))
                out.append(("class:name", f" {node.name}  "))
                out.extend(self._value_fragments(e, max(self._size().columns - self._left_width() - 25, 10)))
                out.append(("", "\n"))
            out.append(("class:dim", "  Enter opens the first step; o opens its full value\n"))
        return out

    # ========================================================= memory view

    def _memory_lines(self) -> StyleAndTextTuples:
        width = self._left_width()
        if self.trace.memory is None:
            return [("class:dim", " Memory was not recorded for this trace.\n"
                                  " Set tracing.memory = True and record again.\n")]
        rows = self.memory_rows
        out: StyleAndTextTuples = [
            ("class:colhead", f" {'net':>10} {'count':>7}  {'file:line'}".ljust(width) + "\n"),
        ]
        height = self._body_height() - 1
        self.memory_cursor = max(0, min(self.memory_cursor, max(len(rows) - 1, 0)))
        self.memory_top = _ensure_visible(self.memory_cursor, self.memory_top, height)
        for i in range(self.memory_top, min(self.memory_top + height, len(rows))):
            stat = rows[i]
            text = f"{real_loc(stat.filename, stat.line)}"
            line: StyleAndTextTuples = [
                ("class:name" if stat.size > 0 else "class:wait", f" {stat.size / 1024:>+10.1f}K"),
                ("class:dim", f" {stat.count:>7}  "),
                ("" if stat.size >= 0 else "class:wait", fit(text, max(width - 22, 10))),
            ]
            if i == self.memory_cursor:
                line = [(f"{sty} class:sel", tx) for sty, tx in line]
            out.extend(line)
            out.append(("", "\n"))
        if not rows:
            out.append(("class:dim", "  no net allocations were captured\n"))
        return out

    def _memory_details(self) -> StyleAndTextTuples:
        if self.trace.memory is None or not self.memory_rows:
            return []
        stat = self.memory_rows[self.memory_cursor]
        line = stat.line
        out: StyleAndTextTuples = [
            ("class:title", f" {real_loc(stat.filename, line)}\n\n"),
        ]
        self._kv(out, "net", ("class:value", f"{stat.size / 1024:+.1f} KiB"))
        self._kv(out, "blocks", ("", f"{stat.count:+d}"))
        self._kv(out, "peak", ("", f"{self.trace.memory.peak / 1024:.1f} KiB"),
                 ("class:dim", " whole process while recording"))
        source = linecache.getline(stat.filename, line).strip()
        if source:
            out.append(("", "\n"))
            out.append(("class:title", " Source\n"))
            out.append(("class:current", f"  {source}\n"))
        by_task = getattr(self.trace.memory, "by_task", None)
        if by_task:
            out.append(("", "\n"))
            out.append(("class:title", " Approximate net change while each task held control\n"))
            for name, size in sorted(by_task.items(), key=lambda kv: abs(kv[1]), reverse=True)[:8]:
                out.append(("class:dim", f"  {fit(name, 24)} {size / 1024:>+9.1f} KiB\n"))
        out.append(("", "\n"))
        out.append(("class:dim", "  tracemalloc attributes allocations to the line that made them.\n"
                                 "  This is net growth, not total allocation volume. Task figures are\n"
                                 "  sampled at outermost suspensions and are approximate.\n"))
        return out

    # ========================================================= OS events

    def _os_lines(self) -> StyleAndTextTuples:
        if not self.os_all:
            return [("class:dim", " No OS events were recorded.\n"
                                  " Set tracing.audit = True before recording, or attach a strace log\n"
                                  " with lens.attach_strace('/tmp/syscall.log').\n")]
        width = self._left_width()
        height = self._body_height() - 1
        self.os_cursor = max(0, min(self.os_cursor, max(len(self.os_rows) - 1, 0)))
        self.os_top = _ensure_visible(self.os_cursor, self.os_top, height)
        out: StyleAndTextTuples = [
            ("class:colhead",
             f" {'time':>9} {'kind':<8} {'thread':<10} {'duration':>9} "
             f"{'event / syscall':<22} args".ljust(width) + "\n"),
        ]
        for r in range(self.os_top, min(self.os_top + height, len(self.os_rows))):
            event = self.os_rows[r]
            thread = event.thread.rsplit("#", 1)[-1] if event.thread else ""
            thread = thread[-10:]
            src = "syscall" if event.source == "syscall" else "audit"
            dur = duration(event.dur_ns) if event.dur_ns is not None else ""
            line: StyleAndTextTuples = [
                ("class:time", f" {self._at(event.t_ns):>9} "),
                ("class:wait" if src == "syscall" else "class:kind.ccall",
                 f"{src:<8}"),
                ("class:dim", f" {fit(thread, 10)} "),
                ("class:time", f"{dur:>9} "),
                ("class:name", f"{fit(event.name, 22)} "),
                ("", fit(event.args, max(width - 66, 12)).rstrip()),
            ]
            if r == self.os_cursor:
                line = [(f"{style} class:sel", text) for style, text in line]
            out.extend(line)
            out.append(("", "\n"))
        return out

    def _os_details(self) -> StyleAndTextTuples:
        if not self.os_rows:
            return []
        event = self.os_rows[self.os_cursor]
        out: StyleAndTextTuples = [("class:title", f" {event.name}\n\n")]
        kv = lambda k, *v: self._kv(out, k, *v)  # noqa: E731
        kv("source", ("", event.source))
        kv("time", ("", self._at(event.t_ns)))
        if event.thread:
            kv("thread", ("", event.thread))
        if event.dur_ns is not None:
            kv("duration", ("", duration(event.dur_ns)))
        out.append(("", "\n"))
        out.append(("class:label", "  args\n"))
        for line in _wrap(event.args or "(none)", max(self._size().columns - self._left_width() - 8, 20)):
            out.append(("", f"  {line}\n"))
        if event.result:
            out.append(("", "\n"))
            out.append(("class:label", "  result\n"))
            for line in _wrap(event.result, max(self._size().columns - self._left_width() - 8, 20)):
                out.append(("class:value", f"  {line}\n"))
        if event.step >= 0 and event.step < len(self.trace.events):
            step = self.trace.events[event.step]
            node = self.trace.nodes[step.node]
            out.append(("", "\n"))
            kv("python", ("class:dim", f"nearest step {event.step + 1}: {node.name}"))
            lines = linecache.getlines(node.filename)
            line_no = step.lines[-1] if step.lines else 0
            if 0 < line_no <= len(lines):
                out.append(("class:current", f"  {lines[line_no - 1].strip()}\n"))
            out.append(("class:dim", "  Enter jumps to that Python step\n"))
        out.append(("", "\n"))
        out.append(("class:dim", "  audit rows are Python-visible OS actions (sys.addaudithook);\n"
                                 "  syscall rows come from an imported strace log.\n"))
        return out

    # ========================================================= C stacks

    def _top_c_frame(self) -> str:
        if not self.c_samples:
            return ""
        counts: dict[str, int] = {}
        for sample in self.c_samples:
            if not sample.frames:
                continue
            name = sample.frames[-1].name or "[unknown]"
            counts[name] = counts.get(name, 0) + 1
        if not counts:
            return ""
        return max(counts, key=counts.get)

    def _cstack_lines(self) -> StyleAndTextTuples:
        height = self._body_height() - 1
        if self.c_stack_profile is None:
            message = [
                ("class:dim", " No C stack samples were recorded.\n"),
                ("class:dim", " Enable C stacks with S then n, or run `ptlens ... --c-stacks`.\n"),
                ("class:dim", " C stacks need Linux/WSL perf (`sudo apt install linux-perf`).\n"),
            ]
            if self.trace.c_stack_error:
                message = [("class:error", " C stacks are unavailable: " + self.trace.c_stack_error + "\n"),
                           ("class:dim", " On WSL/Linux install perf; on Windows there is no perf backend yet.\n")]
            return message
        if not self.c_samples:
            return [("class:dim",
                     " perf ran but returned no C stack samples.\n"
                     " Short commands can finish between samples; try a longer command or --perf-hz 199.\n")]
        if not self.c_rows:
            return [("class:dim", " No C-stack samples match the current filter.\n")]
        width = self._left_width()
        self.c_cursor = max(0, min(self.c_cursor, max(len(self.c_rows) - 1, 0)))
        self.c_top = _ensure_visible(self.c_cursor, self.c_top, height)
        out: StyleAndTextTuples = [
            ("class:colhead",
             f" {'time':>9} {'tid':>7} {'comm':<12} {'frames':>6}  {'leaf (innermost C frame)'}".ljust(width) + "\n"),
        ]
        for r in range(self.c_top, min(self.c_top + height, len(self.c_rows))):
            sample = self.c_rows[r]
            leaf = sample.frames[-1].name if sample.frames else "(no callchain)"
            line: StyleAndTextTuples = [
                ("class:time", f" {self._at(sample.t_ns):>9} "),
                ("class:dim", f"{sample.tid:>7} "),
                ("class:name", f"{fit(sample.comm, 12)} "),
                ("class:time", f"{len(sample.frames):>6}  "),
                ("class:name", fit(leaf, max(width - 47, 15)).rstrip()),
            ]
            if r == self.c_cursor:
                line = [(f"{style} class:sel", text) for style, text in line]
            out.extend(line)
            out.append(("", "\n"))
        return out

    def _cstack_details(self) -> StyleAndTextTuples:
        if not self.c_rows:
            return []
        sample = self.c_rows[self.c_cursor]
        out: StyleAndTextTuples = [
            ("class:title", f" C stack at {self._at(sample.t_ns)}\n\n"),
        ]
        kv = lambda k, *v: self._kv(out, k, *v)  # noqa: E731
        kv("tid", ("", str(sample.tid)))
        if sample.comm:
            kv("process", ("", sample.comm))
        if self.c_stack_profile is not None and self.c_stack_profile.frequency:
            kv("perf", ("", f"{self.c_stack_profile.frequency} Hz CPU-clock samples"))
        if 0 <= sample.step < len(self.trace.events):
            step = self.trace.events[sample.step]
            node = self.trace.nodes[step.node]
            kv("python", ("class:dim", f"nearest step {sample.step + 1}: {node.name}"))
            lines = linecache.getlines(node.filename)
            line_no = step.lines[-1] if step.lines else 0
            if 0 < line_no <= len(lines):
                out.append(("class:current", f"  {lines[line_no - 1].strip()}\n"))
            out.append(("class:dim", "  Enter jumps to that Python step\n"))
        out.append(("", "\n"))
        if not sample.frames:
            out.append(("class:dim", "  perf did not capture a call chain for this sample.\n"))
            return out
        out.append(("class:label", "  C stack (outermost → innermost)\n"))
        for depth, frame in enumerate(sample.frames):
            leaf = depth == len(sample.frames) - 1
            module = os.path.basename(frame.module) if frame.module else ""
            address = f" @ {frame.address}" if frame.address else ""
            tag = "leaf" if leaf else f"{depth:>2}"
            out.append(("class:dim", f"  {tag}  "))
            out.append(("class:name" if leaf else "class:value", frame.name or "[unknown]"))
            out.append(("class:dim", f"  ({module}{address})\n" if (module or address) else "\n"))
        out.append(("", "\n"))
        out.append(("class:dim",
                    "  These are native C/C++ frames, including CPython internals such as\n"
                    "  _PyEval_EvalFrameDefault.  Unknown symbols depend on perf's symbolization\n"
                    "  of the interpreter and installed debug symbols.\n"))
        return out

    # ======================================================== flame / sample

    def _flame_lines(self) -> StyleAndTextTuples:
        if self.trace.sampling is None:
            return [("class:dim", " No sampling data was recorded.\n"
                                  " Set tracing.mode = 'sample' (or 'both') and record again.\n")]
        rows = self.flame_rows
        out: StyleAndTextTuples = [("class:colhead", " samples  flame (inclusive; children follow parent)\n")]
        height = self._body_height() - 1
        self.flame_cursor = max(0, min(self.flame_cursor, max(len(rows) - 1, 0)))
        self.flame_top = _ensure_visible(self.flame_cursor, self.flame_top, height)
        total = max(self.trace.sampling.count, 1)
        for i in range(self.flame_top, min(self.flame_top + height, len(rows))):
            depth, node = rows[i]
            frac = node.samples / total
            line: StyleAndTextTuples = [
                ("class:time", f" {node.samples:>7} "),
                ("class:bar", bar(frac, 10)),
                ("", " " + "  " * min(depth, 10)),
                ("class:name" if depth == 0 else "", fit(node.name, max(self._left_width() - 28 - 2 * depth, 10))),
            ]
            if i == self.flame_cursor:
                line = [(f"{sty} class:sel", tx) for sty, tx in line]
            out.extend(line)
            out.append(("", "\n"))
        if not rows:
            out.append(("class:dim", "  no stack samples were captured (the command may be too short)\n"))
        return out

    def _flame_details(self) -> StyleAndTextTuples:
        if self.trace.sampling is None or not self.flame_rows:
            return []
        depth, node = self.flame_rows[self.flame_cursor]
        profile = self.trace.sampling
        out: StyleAndTextTuples = [("class:title", f" {node.name}\n\n")]
        self._kv(out, "samples", ("", f"{node.samples} of {profile.count}"))
        self._kv(out, "inclusive", ("", f"{100 * node.samples / max(profile.count, 1):.1f}%"))
        self._kv(out, "interval", ("", f"{profile.interval_ns / 1e6:.2f} ms"))
        self._kv(out, "threads", ("", ", ".join(profile.threads) or "-"))
        out.append(("", "\n"))
        out.append(("class:title", " Children\n"))
        for child in sorted(node.children.values(), key=lambda n: n.samples, reverse=True)[:12]:
            out.append(("", f"  {child.samples:>7}  {child.name}\n"))
        return out

    def _sampling_summary(self) -> list[StyleAndTextTuples]:
        profile = self.trace.sampling
        out: list[StyleAndTextTuples] = []
        out.append([("class:title", " Sampled run")])
        out.append([("", f"   {profile.count} stack samples, {duration(profile.duration_ns)} wall, "
                         f"every {profile.interval_ns / 1e6:.2f} ms.")])
        if profile.dropped:
            out.append([("class:error", f"   {profile.dropped} samples were dropped at the cap.")])
        out.append([("", f"   Threads: {', '.join(profile.threads) or 'not recorded'}.")])
        out.append([])
        out.append([("class:title", " Sampled functions")])
        for stat in self.sampling_stats[:20]:
            out.append([
                ("class:time", f"   {stat.self_ns / 1e6:>9.2f} ms {stat.self_samples:>5} self  "),
                ("class:name", stat.name),
                ("class:dim", f"  {stat.location}"),
            ])
        out.append([])
        out.append([("class:dim", " Press 0 for the flame view, S to change the recording mode.")])
        return out

    # ============================================================= replay

    def _replay_cutoff(self) -> int | None:
        """The event index currently visible at the replay position."""
        if not self.replay_active or not self.replay_ids:
            return None
        pos = min(max(self.replay_pos, 0), len(self.replay_ids) - 1)
        return self.replay_ids[pos]

    def _flow_hidden_mask(self):
        cutoff = self._replay_cutoff()
        if cutoff is None:
            return self.hidden_events or None
        events = self.trace.events
        hidden = list(self.hidden_events)
        if len(hidden) < len(events):
            hidden.extend([False] * (len(events) - len(hidden)))
        for i in range(cutoff + 1, len(events)):
            hidden[i] = True
        return hidden

    def _start_replay(self) -> None:
        if self.replay_active:
            return
        if self.view not in ("steps", "flow"):
            self.message = "Replay is available in Steps (3) and Flow (4)."
            self._invalidate()
            return
        ids = list(self.step_ids if self.view == "steps" else self.flow_ids)
        cursor = self.step_cursor if self.view == "steps" else self.flow_cursor
        if not ids:
            self.message = "No visible events to replay."
            self._invalidate()
            return
        if cursor >= len(ids) - 1:
            cursor = 0
        self.replay_ids = ids
        self.replay_pos = max(0, min(cursor, len(ids) - 1))
        self.replay_active = True
        self.replay_playing = True
        self.message = "Replay started; Space pauses, P exits."
        self._apply_filter()
        self._sync_replay_cursors()
        self._schedule_replay()
        self._invalidate()

    def _stop_replay(self) -> None:
        if not self.replay_active:
            return
        current_event = self._replay_cutoff()
        self.replay_active = False
        self.replay_playing = False
        self._cancel_replay_timer()
        self.replay_ids = []
        self.replay_pos = 0
        self._apply_filter()
        if current_event is not None:
            self._sync_cursors_to_event(current_event)
        self.message = "Replay stopped; showing full Flow."
        self._invalidate()

    def _sync_cursors_to_event(self, event: int) -> None:
        if self.step_ids:
            self.step_cursor = min(
                max(bisect_right(self.step_ids, event) - 1, 0), len(self.step_ids) - 1,
            )
        if self.flow_ids:
            self.flow_cursor = min(
                max(bisect_right(self.flow_ids, event) - 1, 0), len(self.flow_ids) - 1,
            )

    def _sync_replay_cursors(self) -> None:
        cutoff = self._replay_cutoff()
        if cutoff is not None:
            self._sync_cursors_to_event(cutoff)

    def _toggle_replay_play(self) -> None:
        if not self.replay_active:
            return
        if self.replay_playing:
            self.replay_playing = False
            self._cancel_replay_timer()
            self.message = "Replay paused."
        else:
            if self.replay_pos >= len(self.replay_ids) - 1:
                self.replay_pos = 0
                self._apply_filter()
                self._sync_replay_cursors()
            self.replay_playing = True
            self.message = "Replay playing."
            self._schedule_replay()
        self._invalidate()

    def _advance_replay(self) -> None:
        self.replay_handle = None
        if not self.replay_active or not self.replay_ids or not self.replay_playing:
            return
        if self.replay_pos + 1 >= len(self.replay_ids):
            self.replay_playing = False
            self.message = "Replay finished; Space restarts, P exits."
            self._invalidate()
            return
        self.replay_pos += 1
        self._apply_filter()
        self._sync_replay_cursors()
        if self.replay_pos + 1 >= len(self.replay_ids):
            self.replay_playing = False
            self.message = "Replay finished; Space restarts, P exits."
        if self.replay_playing:
            self._schedule_replay()
        self._invalidate()

    def _change_replay_speed(self, direction: int) -> None:
        speeds = REPLAY_SPEEDS
        try:
            index = speeds.index(self.replay_speed)
        except ValueError:
            index = speeds.index(REPLAY_DEFAULT_SPEED)
        index = min(max(index + direction, 0), len(speeds) - 1)
        self.replay_speed = speeds[index]
        if self.replay_playing:
            self._schedule_replay()
        self.message = f"Replay speed {self.replay_speed:g}x."
        self._invalidate()

    def _replay_delay(self) -> float:
        if not self.replay_active or not self.replay_ids:
            return 0.0
        if self.replay_pos + 1 >= len(self.replay_ids):
            return 0.0
        prev = self.trace.events[self.replay_ids[self.replay_pos]]
        nxt = self.trace.events[self.replay_ids[self.replay_pos + 1]]
        delta = max(nxt.t_ns - prev.t_ns, 0) / 1e9
        return max(delta, REPLAY_MIN_DELAY) / max(self.replay_speed, 0.01)

    def _cancel_replay_timer(self) -> None:
        handle = self.replay_handle
        self.replay_handle = None
        if handle is not None:
            try:
                handle.cancel()
            except Exception:
                pass

    def _schedule_replay(self) -> None:
        self._cancel_replay_timer()
        if not self.replay_active or not self.replay_playing:
            return
        delay = self._replay_delay()
        if delay <= 0:
            return
        app = getattr(self, "app", None)
        loop = getattr(app, "loop", None) if app is not None else None
        if loop is None:
            return
        try:
            self.replay_handle = loop.call_later(delay, self._advance_replay)
        except Exception:
            self.replay_handle = None

    # ============================================================== flow

    def _rebuild_flow(self) -> None:
        old = self.flow_lanes[self.flow_lane].pid if getattr(self, "flow_lanes", None) else None
        self.flow_lanes, self.flow_rows = build_flow(
            self.trace, self.names, self.flow_collapse,
            show_library=self.flow_show_library,
            hidden_events=self._flow_hidden_mask(),
        )
        self.flow_lane_of = {lane.pid: j for j, lane in enumerate(self.flow_lanes)}
        # Which lifeline each call frame sits on, to mark lifelines on the stack.
        self.node_lane = [-1] * len(self.trace.nodes)
        for row in self.flow_rows:
            e = self.trace.events[row.event]
            if self.node_lane[e.node] < 0:
                self.node_lane[e.node] = row.dst if row.kind in ("call", "resume") else row.src
        for row in self.flow_rows:  # internal rows and anything not yet placed
            e = self.trace.events[row.event]
            if self.node_lane[e.node] < 0:
                self.node_lane[e.node] = row.src
        turn = 0
        self.turn_no = {}
        for row in self.flow_rows:
            if row.turn:
                turn += 1
                self.turn_no[row.event] = turn
        self.turn_count = turn
        objects = [j for j, lane in enumerate(self.flow_lanes) if lane.kind == "object"]
        if old is not None and old in self.flow_lane_of:
            self.flow_lane = self.flow_lane_of[old]
        else:
            self.flow_lane = objects[0] if objects else 0
        self.flow_left = 0

    def _index_lanes(self) -> None:
        self.lane_events: dict[int, list[int]] = {}
        for i, e in enumerate(self.trace.events):
            self.lane_events.setdefault(self.node_lane[e.node], []).append(i)

    def _flow_geometry(self) -> tuple[int, int, int, int]:
        """(margin width, lane width, visible lanes, label width)."""
        width = self._size().columns
        margin = 17
        longest = max((len(part) for lane in self.flow_lanes if lane.kind != "command"
                       for part in _header_lines(lane.label)), default=8)
        lane_w = min(max(longest + 2, 10), 16)
        label_w = max(int(width * 0.32), 28)
        n = max((width - margin - label_w) // lane_w, 1)
        return margin, lane_w, n, label_w

    def _flow_details_height(self) -> int:
        return max(min(13, self._body_height() // 3), 8)

    def _ensure_lane_visible(self) -> None:
        _, _, n, _ = self._flow_geometry()
        if self.flow_lane < self.flow_left:
            self.flow_left = self.flow_lane
        elif self.flow_lane >= self.flow_left + n:
            self.flow_left = self.flow_lane - n + 1

    def _flow_involves(self, i: int, lane: int) -> bool:
        row = self.flow_rows[i]
        if lane in (row.src, row.dst):
            return True
        return self.flow_lanes[lane].pid in self.trace.events[i].changed

    def _flow_toggle_library(self) -> None:
        """Show or hide library-stub lifelines and rows in Flow, default off."""
        current = self.flow_ids[self.flow_cursor] if self.flow_ids else 0
        self.flow_show_library = not self.flow_show_library
        self._rebuild_flow()
        self._index_lanes()
        self._apply_filter()
        self.flow_cursor = max(bisect_right(self.flow_ids, current) - 1, 0)
        self.message = ("showing library call stubs in Flow" if self.flow_show_library
                        else "hiding library call stubs in Flow (Tree/Steps still show them)")

    def _flow_toggle_changes(self) -> None:
        """Filter Flow down to steps that changed an attribute."""
        current = self.flow_ids[self.flow_cursor] if self.flow_ids else 0
        self.flow_changes_only = not self.flow_changes_only
        self._apply_filter()
        self.flow_cursor = max(bisect_right(self.flow_ids, current) - 1, 0)
        if self.flow_changes_only and not self.flow_ids:
            self.message = "changes only: no attribute changes recorded in this trace"
        else:
            self.message = ("changes only" if self.flow_changes_only
                            else "showing all flow steps")

    def _goto_flow_change(self, direction: int) -> None:
        """Jump to the next/previous attribute-change row in the Flow list."""
        r = self.flow_cursor + direction
        while 0 <= r < len(self.flow_ids):
            i = self.flow_ids[r]
            event = self.trace.events[i]
            if event.changed:
                self.flow_cursor = r
                if not self.flow_focus:
                    for pid in event.changed:
                        lane = self.flow_lane_of.get(pid)
                        if lane is not None:
                            self.flow_lane = lane
                            break
                return
            r += direction
        self.message = ("no later attribute change" if direction > 0
                        else "no earlier attribute change")

    def _flow_row_lines(self, r: int) -> int:
        return 2 if self.flow_rows[self.flow_ids[r]].turn else 1

    def _flow_scroll(self, height: int) -> None:
        if self.flow_cursor < self.flow_top:
            self.flow_top = self.flow_cursor
        while self.flow_top < self.flow_cursor and sum(
            self._flow_row_lines(r) for r in range(self.flow_top, self.flow_cursor + 1)
        ) > height:
            self.flow_top += 1

    def _change_note(self, i: int, width: int) -> StyleAndTextTuples:
        changes = self.changes_at.get(i, ())
        if not changes:
            return []
        c = changes[0]
        more = f"  +{len(changes) - 1}" if len(changes) > 1 else ""
        text = f"  ◆ {self.names(c.participant)}.{c.attr} = {c.new if c.new is not None else '(deleted)'}"
        return [("class:changed", fit(text, max(width - len(more), 4)).rstrip()), ("class:dim", more)]

    def _flow_diagram(self) -> StyleAndTextTuples:
        if not self.flow_lanes:
            if self.replay_active:
                return [("class:dim", " No Flow rows have happened yet at this replay position.\n")]
            if any(self.hidden_events):
                return [("class:dim",
                         " All Flow rows are hidden by suppression patterns (S to change).\n")]
            if any(self.trace.nodes[e.node].stub for e in self.trace.events):
                return [("class:dim",
                         " Only library stubs were recorded. Press u to show them, or use "
                         "Tree/Steps.\n")]
            return [("class:dim", " Nothing was recorded.\n")]
        self._ensure_lane_visible()
        margin, lane_w, n, label_w = self._flow_geometry()
        lanes = self.flow_lanes
        visible = range(self.flow_left, min(self.flow_left + n, len(lanes)))
        diagram_w = n * lane_w
        width = self._size().columns

        def center(lane: int) -> int:
            if lane < self.flow_left:
                return -1
            if lane >= self.flow_left + n:
                return diagram_w
            return (lane - self.flow_left) * lane_w + lane_w // 2

        # Header: lifeline names on two lines ("main" over "Task(tid=1)").
        more = []
        if self.flow_left > 0:
            more.append(f"{self.flow_left} more left")
        if self.flow_left + n < len(lanes):
            more.append(f"{len(lanes) - self.flow_left - n} more right ([ ])")
        out: StyleAndTextTuples = []
        for line_no in (0, 1):
            out.append(("", " " * margin))
            for j in visible:
                parts = ["command", lanes[j].label] if lanes[j].kind == "command" else _header_lines(lanes[j].label)
                text = parts[line_no] if line_no < len(parts) else ""
                text = fit(text, lane_w - 1).rstrip().center(lane_w)
                if j == self.flow_lane:
                    style = "class:sel"
                elif lanes[j].kind == "object":
                    style = "class:name"
                elif lanes[j].kind in SUSPENDABLE:
                    style = "class:wait"
                else:
                    style = "class:colhead"
                out.append((style, text))
            out.append(("", " " * (diagram_w - len(visible) * lane_w)))
            out.append(("class:dim", fit(" " + "   ".join(more), label_w) if line_no == 0 else ""))
            out.append(("", "\n"))
        out.append(("class:dim", fit(
            "   ▶ receiver   ── call/resume   ┄┄ return/yield   "
            "┃ active frame   • inside one lifeline   ◆ change", width - 1).rstrip() + "\n"))

        # Visibility status is generated at the top of the diagram so it is
        # always visible, no matter which rows are scrolled to. This explains
        # why step numbers can jump and keeps the command header quieter.
        shown = len(self.flow_ids)
        changes = sum(1 for e in self.trace.events if e.changed)
        status = f" rows {shown}/{len(self.trace.events)}"
        if changes:
            status += f"  ◆ {plural(changes, 'change')}"
        if self.flow_changes_only:
            status += "  changes only (C)"
        if self.flow_focus:
            status += f"  focused on {lanes[self.flow_lane].label} (f)"
        hidden = []
        rows = self.flow_rows
        if not self.flow_show_library and any(row.library for row in rows):
            hidden.append("library stubs (u)")
        if not self.flow_show_folded and any(row.folded for row in rows):
            hidden.append("trivial returns (r)")
        kinds = self.show.get("flow", {})
        levels = set(self.trace.levels)
        events = self.trace.events
        if "C calls" in levels and not kinds.get("ccall", True) and any(
                e.kind == "ccall" for e in events):
            hidden.append("C calls (c)")
        if "lines" in levels and not kinds.get("line", False) and any(
                e.kind == "line" and not e.changed for e in events):
            hidden.append("non-change lines (s)")
        if "bytecode" in levels and not kinds.get("op", False) and any(
                e.kind == "op" for e in events):
            hidden.append("bytecode (b)")
        if hidden:
            status += "  hidden: " + ", ".join(hidden)
        out.append(("class:dim", fit(status, width - 1).rstrip() + "\n"))

        height = self._body_height() - self._flow_details_height() - 5
        self._flow_scroll(height)
        events = self.trace.events
        used = 0
        r = self.flow_top
        while r < len(self.flow_ids) and used < height:
            i = self.flow_ids[r]
            e, row = events[i], self.flow_rows[i]
            if row.turn:
                if used + 2 > height:
                    break
                text = f" turn {self.turn_no.get(i, '?')}: {row.turn} "
                out.append(("class:turn", "──" + text + "─" * max(width - len(text) - 3, 0)))
                out.append(("", "\n"))
                used += 1
            active = {self.node_lane[nid] for nid in e.stack}
            cells = [" "] * diagram_w
            styles = ["class:guide"] * diagram_w
            for j in visible:
                if lanes[j].first <= i <= lanes[j].last or j in active:
                    x = center(j)
                    if j in active:
                        cells[x], styles[x] = "┃", "class:active"
                    else:
                        cells[x] = "│"
                    if j == self.flow_lane:
                        styles[x] = "class:lane.sel" if j not in active else "class:active.sel"
            kind_style = f"class:kind.{row.kind}"
            if row.internal:
                x = center(row.dst)
                if 0 <= x < diagram_w:
                    cells[x], styles[x] = "•", kind_style
            else:
                xs, xd = center(row.src), center(row.dst)
                line = "┄" if row.dashed else "─"
                lo, hi = sorted((xs, xd))
                for x in range(max(lo + 1, 0), min(hi, diagram_w)):
                    cells[x], styles[x] = line, kind_style
                head_x = xd - 1 if xd > xs else xd + 1
                if 0 <= head_x < diagram_w:
                    cells[head_x] = "▶" if xd > xs else "◀"
                if 0 <= xs < diagram_w:
                    cells[xs], styles[xs] = ("├" if xd > xs else "┤"), kind_style
                if xs >= diagram_w or xd >= diagram_w:
                    cells[-1], styles[-1] = "…", kind_style
            for pid in e.changed:
                j = self.flow_lane_of.get(pid)
                if j is not None and j in visible:
                    x = center(j)
                    cells[x], styles[x] = "◆", "class:changed"

            frags: StyleAndTextTuples = [
                ("class:dim", f"{'▸' if r == self.flow_cursor else ' '}{i + 1:>5} "),
                ("class:time", f"{self._at(e.t_ns):>9}  "),
            ]
            run_style, text = styles[0], cells[0]
            for x in range(1, diagram_w):
                if styles[x] == run_style:
                    text += cells[x]
                else:
                    frags.append((run_style, text))
                    run_style, text = styles[x], cells[x]
            frags.append((run_style, text))
            indent = "  " * row.depth if row.internal else ""
            label = fit(" " + indent + row.label, label_w).rstrip()
            frags.append((kind_style, label))
            change_room = width - margin - diagram_w - label_w - 1
            if change_room >= 14:
                frags.extend(self._change_note(i, change_room))
            elif e.changed:
                # Keep the row readable when there is no room for the full
                # "object.attr = value". The selected row shows the detail in
                # the message pane below.
                frags.append(("class:changed", " ◆"))
            if r == self.flow_cursor:
                frags = [(f"{st} class:sel", tx) for st, tx in frags]
            out.extend(frags)
            out.append(("", "\n"))
            used += 1
            r += 1
        if not self.flow_ids:
            out.append(("class:dim", "  no steps match\n"))
        return out

    def _flow_map_state(self, pid: int, step: int) -> str:
        state = self.object_states.state_at(pid, step)
        if not state:
            return ""
        for attr in ("state", "status"):
            if attr in state:
                return f"{attr}={_plain_state_value(state[attr])}"
        recent: dict[str, int] = {}
        for change in self.object_states.by_part.get(pid, ()):
            if change.event > step:
                break
            if change.attr in state and not change.attr.startswith("_"):
                recent[change.attr] = change.event
        if not recent:
            return ""
        attr = max(recent, key=lambda name: (recent[name], name))
        return f"{attr}={_plain_state_value(state[attr])}"

    def _flow_map_states(self, step: int) -> dict[int, str]:
        if step < 0:
            return {}
        states: dict[int, str] = {}
        for index, lane in enumerate(self.flow_lanes):
            if lane.pid < 0 or lane.pid >= len(self.trace.participants):
                continue
            if self.trace.participants[lane.pid].kind != "object":
                continue
            text = self._flow_map_state(lane.pid, step)
            if text:
                states[index] = text
        return states

    def _flow_map_lines(self) -> list[StyleAndTextTuples]:
        width = max(self._size().columns, 1)
        lanes = tuple((lane.pid, lane.label, lane.kind) for lane in self.flow_lanes)
        cutoff = self._replay_cutoff()
        state_step = cutoff if cutoff is not None else len(self.trace.events) - 1
        key = (tuple(self.flow_ids), lanes, id(self.flow_rows), width, state_step)
        if key == self._flow_map_cache_key:
            return self._flow_map_cache_lines
        flow_map = build_flow_map(self.flow_lanes, self.flow_rows, self.flow_ids)
        states = self._flow_map_states(state_step)
        state_note = ""
        if states:
            state_note = (f"state at step {state_step + 1}"
                          if cutoff is not None else "state at end")
        lines = render_flow_map(
            flow_map, self.flow_lanes, width, states=states, state_note=state_note,
        )
        self._flow_map_cache_key = key
        self._flow_map_cache_lines = lines
        return lines

    def _flow_map_pane(self) -> StyleAndTextTuples:
        lines = self._flow_map_lines()
        height = max(self._body_height(), 1)
        width = max(self._size().columns, 1)
        max_width = max(
            (sum(len(text) for _, text in line) for line in lines), default=0,
        )
        self.flow_map_top = max(0, min(self.flow_map_top, len(lines) - height))
        self.flow_map_left = max(0, min(self.flow_map_left, max_width - width))
        out: StyleAndTextTuples = []
        for line in lines[self.flow_map_top:self.flow_map_top + height]:
            out.extend(_slice_styled_text(line, self.flow_map_left, width))
            out.append(("", "\n"))
        return out

    def _flow_message_pane(self) -> StyleAndTextTuples:
        if not self.flow_ids:
            return []
        t = self.trace
        i = self.flow_ids[self.flow_cursor]
        e, row = t.events[i], self.flow_rows[i]
        node = t.nodes[e.node]
        width = max(self._size().columns // 2 - 2, 20)
        line_no = e.lines[-1] if e.lines else 0
        turn = bisect_right(sorted(self.turn_no), i)
        if not self.turn_count:
            turn_text = ""
        elif turn == 0:
            turn_text = "  before turn 1"
        else:
            turn_text = f"  turn {turn} of {self.turn_count}"
        out: StyleAndTextTuples = [
            ("class:title", f" Step {i + 1}"),
            ("class:dim", f" of {len(t.events)}  {self._at(e.t_ns)}{turn_text}  "),
            (f"class:kind.{row.kind}", row.kind),
            ("", "\n"),
        ]
        lanes = self.flow_lanes
        src = "the prompt" if row.src < 0 else lanes[row.src].label
        dst = "the prompt" if row.dst < 0 else lanes[row.dst].label
        verb = {"call": "calls", "return": "returns to", "yield": "yields to", "resume": "resumes",
                "unwind": "raises into"}.get(row.kind)
        if row.internal or verb is None:
            what: StyleAndTextTuples = [("", "inside "), ("class:name", dst)]
        else:
            what = [("class:name", src), ("", f" {verb} "), ("class:name", dst)]
        self._kv(out, "what", *what)
        self._kv(out, "message", (f"class:kind.{row.kind}", fit(row.label, width - 15).rstrip()))
        self._kv(out, "running", ("", f"{node.name}  "), ("class:dim", real_loc(node.filename, line_no)))
        lines = linecache.getlines(node.filename)
        if lines and 0 < line_no <= len(lines):
            self._kv(out, "line", ("class:current", fit(lines[line_no - 1].strip(), width - 15).rstrip()))
        for c in self.changes_at.get(i, ())[: max(self._flow_details_height() - 7, 1)]:
            old = "(new)" if c.old is None else c.old
            new = "(deleted)" if c.new is None else c.new
            self._kv(out, "changed", ("class:changed", f"{self.names(c.participant)}.{c.attr}  "),
                     ("class:dim", fit(old, 16).rstrip()), ("", " → "),
                     ("class:changed", fit(new, max(width - 40, 8)).rstrip()))
        return out

    def _flow_state_pane(self) -> StyleAndTextTuples:
        if not self.flow_lanes or not self.flow_ids:
            return []
        t = self.trace
        i = self.flow_ids[self.flow_cursor]
        lane = self.flow_lanes[self.flow_lane]
        width = max(self._size().columns - self._size().columns // 2 - 2, 20)
        out: StyleAndTextTuples = [("class:title", f" {lane.label}"),
                                   ("class:dim", f"   at step {i + 1}   h/l or [ ] other lifeline\n")]
        if lane.pid == LOOP_ID:
            out.append(("class:dim", "  asyncio's event loop (not traced). It starts and resumes tasks\n"
                                     "  that no traced code drives.\n"))
            return out
        p = t.participants[lane.pid]
        if p.kind == "command":
            out.append(("class:dim", "  the command you ran at the prompt\n"))
            return out
        if p.kind == "object":
            out.append(("class:dim", " " + fit(self._origin(p.id), width - 2).rstrip() + "\n"))
            state = self.object_states.state_at(p.id, i)
            if state is None:
                out.append(("class:dim", "  does not exist yet at this step\n"))
                return out
            now = self.object_states.changes_at(p.id, i)
            name_w = min(max([len(a) for a in state] + [4]), 16)
            for attr, value in list(state.items())[: max(self._flow_details_height() - 3, 3)]:
                changed = attr in now
                out.append(("class:changed" if changed else "class:label", f"  {'◆' if changed else ' '} {fit(attr, name_w)} "))
                out.append(("class:changed" if changed else "class:value", fit(value, width - name_w - 6).rstrip()))
                if changed and now[attr].old is not None:
                    out.append(("class:dim", f"  was {fit(now[attr].old, 20).rstrip()}"))
                out.append(("", "\n"))
            return out
        # A task, coroutine or function lifeline: what its innermost frame on
        # this lifeline is doing, and its locals.
        ids = self.lane_events.get(self.flow_lane, [])
        k = bisect_right(ids, i) - 1
        if k < 0:
            out.append(("class:dim", "  not started yet\n"))
            return out
        last = t.events[ids[k]]
        status = {"yield": "suspended (waiting)", "return": "finished", "unwind": "failed"}.get(last.kind, "running")
        if last.kind == "yield":
            waiting = self.names.rename(last.value)
            if waiting and waiting != "None":
                status = f"suspended, waiting on {waiting}"
        frame = t.nodes[last.node]
        out.append(("class:dim", f"  {fit(status, width - 2).rstrip()}; in {frame.name}, "
                                  f"locals as of step {ids[k] + 1}\n"))
        name_w = min(max([len(nm) for nm, _ in last.locals] + [4]), 16)
        for nm, value in last.locals[: max(self._flow_details_height() - 3, 3)]:
            out.append(("class:label", f"   {fit(nm, name_w)} "))
            out.append(("class:value", fit(value, width - name_w - 5).rstrip() + "\n"))
        return out

    # ======================================================== provenance

    def _origin(self, pid: int) -> str:
        """Where an object came from: who created it, or where it was first seen."""
        t = self.trace
        p = t.participants[pid]
        if p.first_event >= len(t.events):
            return ""
        node = t.nodes[t.events[p.first_event].node]
        if node.name.endswith("__init__") and node.owner == pid and node.parent is not None:
            creator = t.nodes[node.parent]
            first = t.events[node.first_event]
            line = first.lines[-2] if len(first.lines) >= 2 else 0
            who = "the command" if is_command(creator) else creator.name
            return f"created by {who} at {real_loc(creator.filename, line)}, step {p.first_event + 1}"
        if node.name.endswith("__init__") and node.owner == pid:
            return f"created by the command, step {p.first_event + 1}"
        return f"first seen in {node.name}, step {p.first_event + 1}"

    def _held_in(self, pid: int) -> str:
        """Which attributes and local variables held the object."""
        t = self.trace
        name = self.names(pid)
        containers = []
        for q in t.participants:
            if q.kind != "object" or q.id == pid:
                continue
            attrs: list[str] = []
            for attr, value in q.initial.items():
                if name in value and attr not in attrs:
                    attrs.append(attr)
            for c in self.object_states.by_part.get(q.id, ()):
                if c.new is not None and name in c.new and c.attr not in attrs:
                    attrs.append(c.attr)
            containers += [f"{self.names(q.id)}.{a}" for a in attrs]
        by_var: dict[str, list[str]] = {}
        for func, var in t.participants[pid].held_as:
            by_var.setdefault(var, []).append(func.rsplit(".", 1)[-1] if "." in func else func)
        local_text = "; ".join(f"`{v}` in {', '.join(fs)}" for v, fs in by_var.items())
        parts = []
        if containers:
            parts.append("held in " + ", ".join(containers))
        if local_text:
            parts.append("as " + local_text)
        return "; ".join(parts)

    # =========================================================== objects

    def _object_history(self, pid: int) -> list[tuple[int, str, str | None, str | None, int, int]]:
        """(step, name, old, new, during node, line) for an object or coroutine."""
        t = self.trace
        p = t.participants[pid]
        if p.kind == "object":
            return [(c.event, c.attr, c.old, c.new, c.during, c.line)
                    for c in self.object_states.by_part.get(pid, ())]
        out = []
        prev: dict[str, str] = {}
        for i in self.part_events.get(pid, ()):
            e = t.events[i]
            if e.kind in ("ccall", "op"):
                continue
            now = dict(e.locals)
            for name in list(prev) + [n for n in now if n not in prev]:
                if prev.get(name) != now.get(name):
                    out.append((i, name, prev.get(name), now.get(name), e.node, e.lines[-1] if e.lines else 0))
            prev = now
        return out

    def _timelines(self, pid: int) -> list[tuple[str, list[str], int]]:
        """Per attribute (or local): its sequence of values and change count."""
        p = self.trace.participants[pid]
        seqs: dict[str, list[str]] = {}
        counts: dict[str, int] = {}
        if p.kind == "object":
            for attr, value in p.initial.items():
                seqs[attr] = [value]
        for _, name, old, new, *_ in self._object_history(pid):
            seq = seqs.setdefault(name, [])
            if not seq and old is not None:
                seq.append(old)
            value = "(deleted)" if new is None else new
            if not seq or seq[-1] != value:
                seq.append(value)
            counts[name] = counts.get(name, 0) + 1
        return [(name, seq, counts.get(name, 0)) for name, seq in seqs.items()]

    def _objects_lines(self) -> StyleAndTextTuples:
        width = self._left_width()
        rows = self.object_rows
        parts = self.trace.participants
        def row_label(pid: int) -> str:
            task = self.coro_task.get(pid)
            if task is not None:
                return f"{parts[pid].label.rsplit('#', 1)[0].rsplit('.', 1)[-1]}  in {task}"
            return self.coro_root.get(pid, self.names(pid))
        name_w = max(min(max([len(row_label(p)) for p in rows] + [10]), width - 12), 10)
        out: StyleAndTextTuples = []
        height = self._body_height()
        self.object_top = _ensure_visible(self.object_cursor, self.object_top, height - 3)
        section = None
        for r in range(self.object_top, min(self.object_top + height - 2, len(rows))):
            p = parts[rows[r]]
            group = "Your objects" if p.kind == "object" else "Coroutines and generators"
            if group != section:
                section = group
                if out:
                    out.append(("", "\n"))
                out.append(("class:title", f" {group}"))
                out.append(("class:dim", "  changes\n" if group == "Your objects" else "  local changes\n"))
            label = row_label(p.id)
            line: StyleAndTextTuples = [
                ("class:name" if p.kind == "object" else "class:wait", f"   {fit(label, name_w)}"),
                ("class:dim", f"{len(self._object_history(p.id)):>6}"),
            ]
            if r == self.object_cursor:
                line = [(f"{st} class:sel", tx) for st, tx in line]
            out.extend(line)
            out.append(("", "\n"))
        if not rows:
            out.append(("class:dim", "  no objects match\n"))
        return out

    def _object_details(self) -> StyleAndTextTuples:
        if not self.object_rows:
            return []
        t = self.trace
        pid = self.object_rows[self.object_cursor]
        p = t.participants[pid]
        width = max(self._size().columns - self._left_width() - 2, 30)
        out: StyleAndTextTuples = [("class:title", f" {self.coro_root.get(pid, self.names(pid))}\n")]
        if p.kind == "object":
            out.append(("class:dim", " " + fit(self._origin(pid), width - 2).rstrip() + "\n"))
            held = self._held_in(pid)
            if held:
                for chunk in _wrap(held, width - 2):
                    out.append(("class:dim", f" {chunk}\n"))
        else:
            task = self.coro_task.get(pid)
            where = f", part of task {task}" if task else ""
            out.append(("class:dim", f" {p.kind}, started at step {p.first_event + 1}{where}\n"))
        out.append(("", "\n"))

        timelines = self._timelines(pid)
        if not timelines:
            out.append(("class:dim", " no attributes recorded\n" if p.kind == "object" else " no locals recorded\n"))
            return out
        self.attr_cursor = min(self.attr_cursor, len(timelines) - 1)
        label = "attribute" if p.kind == "object" else "local"
        name_w = min(max([len(n) for n, _, _ in timelines] + [len(label)]), 16)
        hist_w = max(width - name_w - 12, 12)
        out.append(("class:colhead", f" {fit(label, name_w)}  {'changes':>7}  history".ljust(width - 1)))
        out.append(("", "\n"))
        arrow = " → "
        for k, (name, seq, count) in enumerate(timelines):
            sel = k == self.attr_cursor
            chunks = _wrap(arrow.join(seq), hist_w, sep=arrow)
            head: StyleAndTextTuples = [
                ("class:name", f" {fit(name, name_w)}  "),
                ("class:dim", f"{count:>7}  "),
                ("class:value", chunks[0] if chunks else ""),
            ]
            if sel:
                head = [(f"{st} class:sel", tx) for st, tx in head]
            out.extend(head)
            out.append(("", "\n"))
            for chunk in chunks[1:4]:
                out.append(("class:value", " " * (name_w + 12) + chunk + "\n"))
            if len(chunks) > 4:
                out.append(("class:dim", " " * (name_w + 12) + "...\n"))

        # Every change of the selected attribute.
        name = timelines[self.attr_cursor][0]
        history = [h for h in self._object_history(pid) if h[1] == name]
        out.append(("", "\n"))
        out.append(("class:title", f" {name}"))
        out.append(("class:dim", "  every change   [ ] other attribute   Enter: show in Flow\n"))
        exact = "lines" in t.levels
        used = sum(text.count("\n") for _, text in out)
        room = max(self._body_height() - used - 1, 2)
        val_w = max((width - 46) // 2, 8)
        out.append(("class:colhead", f" {'step':>5}  {fit('was', val_w)}  {fit('now', val_w)}  "
                                     f"{'statement' if exact else 'noticed in'}".ljust(width - 1)))
        out.append(("", "\n"))
        for step, _, old, new, during, line in history[:room]:
            node = t.nodes[during]
            if exact and line:
                where = (linecache.getline(node.filename, line).strip() or real_loc(node.filename, line))
            else:
                where = f"{node.name} {real_loc(node.filename, line) if line else ''}"
            out.append(("class:dim", f" {step + 1:>5}  "))
            out.append(("class:dim", fit("(new)" if old is None else old, val_w) + "  "))
            out.append(("class:changed", fit("(deleted)" if new is None else new, val_w) + "  "))
            out.append(("", fit(where, max(width - 2 * val_w - 14, 10)).rstrip() + "\n"))
        if len(history) > room:
            out.append(("class:dim", f" ... {len(history) - room} more; Enter opens Flow\n"))
        return out


    # ========================================================== bindings

    def _create_key_bindings(self):
        common = KeyBindings()
        per_view = {name: KeyBindings() for name in VIEWS}
        search = KeyBindings()
        has_events = Condition(lambda: bool(self.trace.events))
        helping = Condition(lambda: self._overlay())
        in_settings = Condition(lambda: self.show_settings)
        filtered = Condition(lambda: bool(self.filter_text))
        filterable = Condition(lambda: self.view in FILTERABLE and not self._overlay())
        in_history = Condition(lambda: self.show_history)
        in_value = Condition(lambda: self.show_value)
        in_help = Condition(lambda: self.show_help)
        in_views = Condition(lambda: self.show_views)
        replaying = Condition(lambda: self.replay_active)
        map_mode = Condition(lambda: self.flow_map)

        @common.add("j", filter=in_history)
        @common.add("down", filter=in_history)
        @common.add(Keys.ScrollDown, filter=in_history)
        def _(event):
            # The history pane is newest-first, so down means older (lower
            # list index).
            self.history_cursor = max(self.history_cursor - event.arg, 0)

        @common.add("k", filter=in_history)
        @common.add("up", filter=in_history)
        @common.add(Keys.ScrollUp, filter=in_history)
        def _(event):
            self.history_cursor = clamp(self.history_cursor + event.arg, len(self.history))

        @common.add("enter", filter=in_history)
        def _(event):
            if self.history:
                event.app.exit(result=("history", self.history[self.history_cursor]))

        @common.add("j", filter=in_value)
        @common.add("down", filter=in_value)
        @common.add(Keys.ScrollDown, filter=in_value)
        def _(event):
            self.value_top += event.arg

        @common.add("k", filter=in_value)
        @common.add("up", filter=in_value)
        @common.add(Keys.ScrollUp, filter=in_value)
        def _(event):
            self.value_top = max(self.value_top - event.arg, 0)

        @common.add("y", filter=in_value)
        def _(event):
            self._copy_value(event)

        @common.add("c", filter=in_value)
        def _(event):
            self._copy_value(event)

        @common.add("j", filter=in_help)
        @common.add("down", filter=in_help)
        @common.add(Keys.ScrollDown, filter=in_help)
        def _(event):
            self.help_top += event.arg

        @common.add("k", filter=in_help)
        @common.add("up", filter=in_help)
        @common.add(Keys.ScrollUp, filter=in_help)
        def _(event):
            self.help_top = max(self.help_top - event.arg, 0)

        @common.add("c-d", filter=in_help)
        @common.add("pagedown", filter=in_help)
        def _(event):
            self.help_top += max(self._body_height() // 2, 1)

        @common.add("c-u", filter=in_help)
        @common.add("pageup", filter=in_help)
        def _(event):
            self.help_top = max(self.help_top - max(self._body_height() // 2, 1), 0)

        @common.add("g", filter=in_help)
        def _(event):
            self.help_top = 0

        @common.add("G", filter=in_help)
        def _(event):
            self.help_top = 10**9

        @common.add("j", filter=in_views)
        @common.add("down", filter=in_views)
        @common.add(Keys.ScrollDown, filter=in_views)
        def _(event):
            self.views_cursor = min(self.views_cursor + event.arg, len(VIEWS) - 1)

        @common.add("k", filter=in_views)
        @common.add("up", filter=in_views)
        @common.add(Keys.ScrollUp, filter=in_views)
        def _(event):
            self.views_cursor = max(self.views_cursor - event.arg, 0)

        @common.add("g", filter=in_views)
        def _(event):
            self.views_cursor = 0

        @common.add("G", filter=in_views)
        def _(event):
            self.views_cursor = len(VIEWS) - 1

        @common.add("enter", filter=in_views)
        def _(event):
            name = VIEWS[self.views_cursor]
            self.show_views = False
            self._activate_view(name)
            self._focus_main(event.app)

        @common.add("H", filter=~helping)
        def _(event):
            self.show_history = not self.show_history
            self.show_help = self.show_settings = self.show_value = self.show_views = False
            if self.show_history:
                if self.history:
                    self.history_cursor = max(
                        min(self.history_index if self.history_index is not None else len(self.history) - 1,
                            len(self.history) - 1), 0)
                self.settings_cursor = 0
            self._focus_main(event.app)

        @common.add("H", filter=helping & ~in_history)
        def _(event):
            self.show_history = True
            self.show_help = self.show_settings = self.show_value = self.show_views = False
            self.history_cursor = max(
                min(self.history_index if self.history_index is not None else len(self.history) - 1,
                    len(self.history) - 1), 0)
            self._focus_main(event.app)

        @common.add("P", filter=~helping)
        def _(event):
            if self.replay_active:
                self._stop_replay()
            else:
                self._start_replay()

        @common.add("+", filter=~helping & replaying)
        @common.add("=", filter=~helping & replaying)
        def _(event):
            self._change_replay_speed(1)

        @common.add("-", filter=~helping & replaying)
        def _(event):
            self._change_replay_speed(-1)

        @common.add("space", filter=~helping & replaying)
        def _(event):
            self._toggle_replay_play()

        @common.add("q", filter=~helping)
        @common.add("c-c")
        def _(event: KeyPressEvent) -> None:
            self._cancel_replay_timer()
            event.app.exit()

        @common.add("escape", eager=True, filter=~helping & ~filtered)
        def _(event):
            event.app.exit()

        @common.add("escape", eager=True, filter=~helping & filtered)
        def _(event):
            self.filter_text = ""
            self._apply_filter()

        @common.add("?")
        def _(event):
            self.show_settings = self.show_history = self.show_value = self.show_views = False
            self.show_help = not self.show_help
            if self.show_help:
                self.help_top = 0
            self._focus_main(event.app)

        @common.add("V")
        def _(event):
            self.show_help = self.show_settings = self.show_history = self.show_value = False
            self.show_views = not self.show_views
            if self.show_views:
                self.views_cursor = VIEWS.index(self.view)
                self.views_top = 0
            self._focus_main(event.app)

        @common.add("q", filter=helping)
        @common.add("escape", eager=True, filter=helping)
        def _(event):
            self.show_help = self.show_settings = self.show_history = self.show_value = self.show_views = False
            self._focus_main(event.app)

        @common.add("S")
        def _(event):
            self.show_help = self.show_history = self.show_value = self.show_views = False
            self.show_settings = not self.show_settings
            self.settings_cursor = 0
            self._focus_main(event.app)

        @common.add("H", filter=in_history)
        def _(event):
            self.show_history = False
            self._focus_main(event.app)

        sett = KeyBindings()

        def toggle_level(name: str) -> None:
            setattr(self.settings, name, not getattr(self.settings, name))
            self.message = (f"{name.replace('_', ' ')} {'on' if getattr(self.settings, name) else 'off'}"
                            " for the next recording")

        @sett.add("c")
        def _(event):
            toggle_level("c_calls")

        @sett.add("l")
        def _(event):
            toggle_level("lines")

        @sett.add("b")
        def _(event):
            toggle_level("bytecode")

        @sett.add("m")
        def _(event):
            toggle_level("memory")

        @sett.add("u")
        def _(event):
            toggle_level("library_stubs")

        @sett.add("A")
        def _(event):
            toggle_level("audit")

        @sett.add("n")
        def _(event):
            toggle_level("c_stacks")

        @sett.add("p")
        def _(event):
            modes = ("events", "both", "sample")
            st = self.settings
            try:
                i = modes.index(getattr(st, "mode", "events"))
            except ValueError:
                i = 0
            st.mode = modes[(i + 1) % len(modes)]
            self.message = f"next recording mode: {st.mode}"

        @sett.add("j")
        @sett.add("down")
        @sett.add("s-down")
        @sett.add(Keys.ScrollDown)
        def _(event):
            rows = self._settings_rows()
            self.settings_cursor = min(self.settings_cursor + 1, max(len(rows) - 1, 0))

        @sett.add("k")
        @sett.add("up")
        @sett.add("s-up")
        @sett.add(Keys.ScrollUp)
        def _(event):
            self.settings_cursor = max(self.settings_cursor - 1, 0)

        def add_prompt(mode: str) -> None:
            self.prompt_mode = mode
            self.searching = True
            self.search_buffer.text = ""
            self.search_buffer.cursor_position = 0

        @sett.add("d")
        def _(event):
            rows = self._settings_rows()
            if not rows:
                return
            kind, value = rows[self.settings_cursor]
            removed = None
            if kind == "focus":
                self.settings.unfocus(value)
                removed = f"focus {value}"
            elif kind == "watch":
                self.settings.remove_watch(value)
                removed = f"watch {value}"
            elif kind == "tracepoint":
                pattern = getattr(value, "pattern", str(value))
                self.settings.remove_tracepoint(pattern)
                removed = f"tracepoint {pattern}"
            elif kind == "stop":
                if value in self.settings.stop_conditions:
                    self.settings.stop_conditions.remove(value)
                removed = f"stop {value}"
            elif kind == "suppress":
                self.settings.remove(value)
                removed = f"suppress {value}"
            if removed:
                self.message = f"removed {removed} for the next recording"
                self.settings_cursor = max(min(self.settings_cursor, len(self._settings_rows()) - 1), 0)
                self._apply_filter()

        @sett.add("a")
        def _(event):
            add_prompt("suppress")

        @sett.add("i")
        def _(event):
            add_prompt("focus")

        @sett.add("w")
        def _(event):
            add_prompt("watch")

        @sett.add("t")
        def _(event):
            add_prompt("tracepoint")

        @sett.add("o")
        def _(event):
            add_prompt("stop")

        @common.add("x", filter=~helping)
        def _(event):
            name = self._selected_function()
            if name is None:
                self.message = "select a function first"
                return
            self.settings.add(name)
            self.message = f"suppressed {name}: hidden now and skipped when recording (S to undo)"
            self._apply_filter()

        @common.add("i", filter=~helping)
        def _(event):
            node = self._focusable_node()
            if node is None:
                self.message = "select a call first"
                return
            if not getattr(node, "stub", False):
                self.message = "this call is already traced; focus applies to library stubs"
                return
            pattern = self._module_pattern(node.filename)
            self.settings.focus_on(pattern)
            self.message = f"will trace {pattern} on the next recording (S to undo)"

        @common.add("B", filter=~helping)
        def _(event):
            i = self._current_event_index()
            if i is None:
                self.message = "select a step first"
                return
            if i in self.bookmarks:
                self.bookmarks.discard(i)
                self.message = f"bookmark removed from step {i + 1}"
            else:
                self.bookmarks.add(i)
                self.message = f"bookmarked step {i + 1}"
            self._apply_filter()

        @common.add("a", filter=~helping)
        def _(event):
            i = self._current_event_index()
            if i is None:
                self.message = "select a step first"
                return
            self._note_event = i
            self.prompt_mode = "note"
            self.searching = True
            self.search_buffer.text = self.notes.get(i, "")
            self.search_buffer.cursor_position = len(self.search_buffer.text)
            event.app.layout.focus(self.search_window)

        @common.add("m", filter=~helping)
        def _(event):
            self.marks_only = not self.marks_only
            self.message = "showing only marked/bookmarked steps" if self.marks_only else "showing all steps"
            self._apply_filter()

        @common.add("v", filter=~helping)
        def _(event):
            self._open_value()
            self._focus_main(event.app)

        @common.add("v", filter=in_value)
        def _(event):
            self.show_value = False
            self._focus_main(event.app)

        @common.add(":", filter=~helping)
        def _(event):
            self.prompt_mode = "goto"
            self.searching = True
            self.search_buffer.text = ""
            self.search_buffer.cursor_position = 0
            event.app.layout.focus(self.search_window)

        @common.add("W", filter=~helping)
        def _(event):
            self.prompt_mode = "export_html"
            self.searching = True
            self.search_buffer.text = "ptpython-lens.html"
            self.search_buffer.cursor_position = len(self.search_buffer.text)
            event.app.layout.focus(self.search_window)

        @common.add("J", filter=~helping)
        def _(event):
            self.prompt_mode = "export_json"
            self.searching = True
            self.search_buffer.text = "ptpython-lens.json"
            self.search_buffer.cursor_position = len(self.search_buffer.text)
            event.app.layout.focus(self.search_window)

        @common.add("c-e", filter=Condition(lambda: self.exception is not None and not self._overlay()))
        def _(event):
            event.app.exit(result="exception")

        for view in ("steps", "flow"):

            @per_view[view].add(".")
            def _(event, view=view):
                kinds = ("call", "return", "yield", "resume", "raise", "unwind", "ccall", "line", "op")
                i = kinds.index(self.kind_filter) if self.kind_filter in kinds else -1
                self.kind_filter = kinds[(i + 1) % len(kinds)]
                self._apply_filter()
                self.message = f"kind filter: {self.kind_filter}"

            @per_view[view].add(",")
            def _(event, view=view):
                kinds = ("call", "return", "yield", "resume", "raise", "unwind", "ccall", "line", "op")
                i = kinds.index(self.kind_filter) if self.kind_filter in kinds else 0
                self.kind_filter = kinds[(i - 1) % len(kinds)]
                self._apply_filter()
                self.message = f"kind filter: {self.kind_filter}"

        for view in ("steps", "flow"):
            for key, kind in (("c", "ccall"), ("s", "line"), ("b", "op")):

                @per_view[view].add(key)
                def _(event, view=view, kind=kind):
                    label = {"ccall": "C calls", "line": "lines", "op": "bytecode"}[kind]
                    if label not in self.trace.levels:
                        self.message = f"{label} were not recorded; turn them on in S and record again"
                        return
                    self.show[view][kind] = not self.show[view][kind]
                    self.message = f"{label} {'shown' if self.show[view][kind] else 'hidden'}"
                    self._apply_filter()

        @common.add("/", filter=filterable)
        def _(event):
            self.prompt_mode = "filter"
            self.searching = True
            self.search_buffer.text = self.filter_text
            self.search_buffer.cursor_position = len(self.filter_text)
            event.app.layout.focus(self.search_window)

        @search.add("enter")
        def _(event):
            text = self.search_buffer.text.strip()
            self.searching = False
            mode = self.prompt_mode
            if mode == "suppress":
                if text:
                    self.settings.add(text)
                    self.message = f"suppressing {text}"
            elif mode == "focus":
                if text:
                    self.settings.focus_on(text)
                    self.message = f"will also trace {text} on the next recording"
            elif mode == "watch":
                if text:
                    try:
                        self.settings.add_watch(text)
                        self.message = f"watching {text} on the next recording"
                    except ValueError as error:
                        self.message = f"watch failed: {error}"
            elif mode == "tracepoint":
                if text:
                    try:
                        self.settings.tracepoint(text)
                        self.message = f"tracepoint {text} on the next recording"
                    except ValueError as error:
                        self.message = f"tracepoint failed: {error}"
            elif mode == "stop":
                if text:
                    try:
                        self.settings.stop_when(text)
                        self.message = f"stop condition {text} on the next recording"
                    except ValueError as error:
                        self.message = f"stop condition failed: {error}"
            elif mode == "note":
                index = getattr(self, "_note_event", None)
                if index is not None and index < len(self.trace.events):
                    if text:
                        self.notes[index] = text
                    else:
                        self.notes.pop(index, None)
                    self.message = "note saved" if text else "note removed"
            elif mode == "goto":
                self._goto_spec(text)
            elif mode in ("export_html", "export_json"):
                self._export_current("html" if mode == "export_html" else "json", text)
            else:
                self.filter_text = text
            self._apply_filter()
            self._focus_main(event.app)

        @search.add("escape", eager=True)
        @search.add("c-c")
        def _(event):
            self.searching = False
            self._focus_main(event.app)

        @common.add("tab")
        def _(event):
            self.show_help = self.show_settings = self.show_history = self.show_value = self.show_views = False
            self._activate_view(VIEWS[(VIEWS.index(self.view) + 1) % len(VIEWS)])

        @common.add("s-tab")
        def _(event):
            self.show_help = self.show_settings = self.show_history = self.show_value = self.show_views = False
            self._activate_view(VIEWS[(VIEWS.index(self.view) - 1) % len(VIEWS)])

        for number, name in VIEW_KEYS.items():

            @common.add(number)
            def _(event, name: str = name) -> None:
                self.show_help = self.show_settings = self.show_history = self.show_value = self.show_views = False
                self._activate_view(name)

        def clamp(value: int, size: int) -> int:
            return min(max(value, 0), max(size - 1, 0))

        def add_list_moves(kb: KeyBindings, get, set_, size) -> None:
            moves = {
                ("j",): 1, ("down",): 1, ("k",): -1, ("up",): -1,
                (Keys.ScrollDown,): 1, (Keys.ScrollUp,): -1,
                ("c-d",): "half", ("pagedown",): "half", ("c-u",): "-half", ("pageup",): "-half",
            }
            for keys, delta in moves.items():

                @kb.add(*keys)
                def _(event, delta=delta):
                    if delta == "half":
                        d = self._body_height() // 2
                    elif delta == "-half":
                        d = -(self._body_height() // 2)
                    else:
                        d = delta * event.arg
                    set_(clamp(get() + d, size()))

            @kb.add("g")
            def _(event):
                set_(0)

            @kb.add("G")
            def _(event):
                set_(max(size() - 1, 0))

        # -- summary
        s = per_view["summary"]

        @s.add("j")
        @s.add("down")
        @s.add(Keys.ScrollDown)
        def _(event):
            self.summary_top += event.arg

        @s.add("k")
        @s.add("up")
        @s.add(Keys.ScrollUp)
        def _(event):
            self.summary_top = max(self.summary_top - event.arg, 0)

        # -- tree
        tr = per_view["tree"]
        add_list_moves(tr, lambda: self.tree_cursor,
                       lambda v: setattr(self, "tree_cursor", v), lambda: len(self.tree_rows))

        @tr.add("l")
        @tr.add("right")
        def _(event):
            node = self._selected_node()
            if node is not None and node.children and node.id not in self.expanded:
                self.expanded.add(node.id)
                self._rebuild_tree_rows()

        @tr.add("h")
        @tr.add("left")
        def _(event):
            node = self._selected_node()
            if node is None:
                return
            if node.id in self.expanded:
                self.expanded.discard(node.id)
                self._rebuild_tree_rows()
            elif node.parent is not None:
                self._select_node(node.parent)

        @tr.add("space", filter=~replaying)
        def _(event):
            node = self._selected_node()
            if node is not None and node.children:
                self.expanded ^= {node.id}
                self._rebuild_tree_rows()

        @tr.add("E")
        def _(event):
            self.expanded = {n.id for n in self.trace.nodes if n.children}
            self._rebuild_tree_rows()

        @tr.add("C")
        def _(event):
            self.expanded = set()
            self._rebuild_tree_rows()
            self.tree_cursor = 0

        @tr.add("enter", filter=has_events)
        def _(event):
            node = self._selected_node()
            if node is not None and self.node_events[node.id]:
                self._goto_event(self.node_events[node.id][0])
                self.view = "steps"

        # -- steps
        st = per_view["steps"]
        add_list_moves(st, lambda: self.step_cursor,
                       lambda v: setattr(self, "step_cursor", v), lambda: len(self.step_ids))

        @st.add("space", filter=~replaying)
        def _(event):
            self._start_replay()

        def current() -> Event:
            return self.trace.events[self.step_ids[self.step_cursor]]

        has_steps = Condition(lambda: bool(self.step_ids))

        @st.add("o", filter=has_steps)
        def _(event):
            d = len(current().stack)
            self._find_event(lambda e: len(e.stack) <= d, +1)

        @st.add("O", filter=has_steps)
        def _(event):
            d = len(current().stack)
            self._find_event(lambda e: len(e.stack) <= d, -1)

        @st.add("u", filter=has_steps)
        def _(event):
            d = len(current().stack)
            self._find_event(lambda e: len(e.stack) < d, +1)

        @st.add("n", filter=has_steps)
        def _(event):
            nid = current().node
            self._find_event(lambda e: e.node == nid, +1)

        @st.add("N", filter=has_steps)
        def _(event):
            nid = current().node
            self._find_event(lambda e: e.node == nid, -1)

        @st.add("t", filter=has_steps)
        def _(event):
            self._select_node(current().node)
            self.view = "tree"

        # -- timeline
        tl = per_view["timeline"]

        @tl.add("j")
        @tl.add("down")
        @tl.add(Keys.ScrollDown)
        def _(event):
            self.lane_cursor = clamp(self.lane_cursor + 1, len(self.lanes))
            self.run_cursor = 0

        @tl.add("k")
        @tl.add("up")
        @tl.add(Keys.ScrollUp)
        def _(event):
            self.lane_cursor = clamp(self.lane_cursor - 1, len(self.lanes))
            self.run_cursor = 0

        @tl.add("l")
        @tl.add("right")
        def _(event):
            if self.lanes:
                self.run_cursor = clamp(self.run_cursor + 1, len(self.lanes[self.lane_cursor].runs))

        @tl.add("h")
        @tl.add("left")
        def _(event):
            self.run_cursor = max(self.run_cursor - 1, 0)

        @tl.add("enter", filter=has_events)
        def _(event):
            if self.lanes:
                run = self.lanes[self.lane_cursor].runs[self.run_cursor]
                self._goto_event(run.first_event)
                self.view = "steps"

        # -- flow
        fl = per_view["flow"]
        add_list_moves(fl, lambda: self.flow_cursor,
                       lambda v: setattr(self, "flow_cursor", v), lambda: len(self.flow_ids))

        map_moves = {
            ("j",): 1, ("down",): 1, ("k",): -1, ("up",): -1,
            (Keys.ScrollDown,): 1, (Keys.ScrollUp,): -1,
            ("c-d",): "half", ("pagedown",): "half",
            ("c-u",): "-half", ("pageup",): "-half",
        }
        for keys, delta in map_moves.items():
            @fl.add(*keys, filter=map_mode)
            def _(event, delta=delta):
                if delta == "half":
                    amount = self._body_height() // 2
                elif delta == "-half":
                    amount = -(self._body_height() // 2)
                else:
                    amount = delta * event.arg
                self.flow_map_top = max(self.flow_map_top + amount, 0)
                event.app.invalidate()

        @fl.add("g", filter=map_mode)
        def _(event):
            self.flow_map_top = 0
            event.app.invalidate()

        @fl.add("G", filter=map_mode)
        def _(event):
            self.flow_map_top = max(
                len(self._flow_map_lines()) - self._body_height(), 0,
            )
            event.app.invalidate()

        @fl.add("M")
        def _(event):
            self.flow_map = not self.flow_map
            if self.flow_map:
                self.flow_map_top = 0
                self.flow_map_left = 0
                self.message = "Flow map: components and aggregated interactions."
            else:
                self.message = "Flow sequence."
            self._focus_main(event.app)
            event.app.invalidate()

        @fl.add("space", filter=~replaying)
        def _(event):
            self._start_replay()

        def select_lane(delta: int) -> None:
            if self.flow_lanes:
                self.flow_lane = clamp(self.flow_lane + delta, len(self.flow_lanes))
                if self.flow_focus:
                    self._apply_filter()

        @fl.add("]")
        @fl.add("l")
        @fl.add("right")
        def _(event):
            select_lane(+1)

        @fl.add("[")
        @fl.add("h")
        @fl.add("left")
        def _(event):
            select_lane(-1)

        @fl.add("f")
        def _(event):
            self.flow_focus = not self.flow_focus
            self._apply_filter()

        @fl.add("e")
        def _(event):
            current = self.flow_ids[self.flow_cursor] if self.flow_ids else 0
            self.flow_collapse = not self.flow_collapse
            self._rebuild_flow()
            self._index_lanes()
            self._apply_filter()
            self.flow_cursor = max(bisect_right(self.flow_ids, current) - 1, 0)
            self.message = ("one lifeline per task" if self.flow_collapse
                            else "one lifeline per coroutine (await chains expanded)")

        @fl.add("r")
        def _(event):
            current = self.flow_ids[self.flow_cursor] if self.flow_ids else 0
            self.flow_show_folded = not self.flow_show_folded
            self._apply_filter()
            self.flow_cursor = max(bisect_right(self.flow_ids, current) - 1, 0)
            self.message = ("showing every step" if self.flow_show_folded
                            else "hiding trivial steps (return None, __init__ returns, chain echoes)")

        @fl.add("C")
        def _(event):
            self._flow_toggle_changes()

        @fl.add("n")
        def _(event):
            self._goto_flow_change(+1)

        @fl.add("N")
        def _(event):
            self._goto_flow_change(-1)

        @fl.add("u")
        def _(event):
            self._flow_toggle_library()

        @fl.add("enter", filter=has_events)
        def _(event):
            if self.flow_ids:
                self._goto_event(self.flow_ids[self.flow_cursor])
                self.view = "steps"

        @fl.add("h", filter=map_mode)
        @fl.add("left", filter=map_mode)
        def _(event):
            self.flow_map_left = max(self.flow_map_left - 8, 0)
            event.app.invalidate()

        @fl.add("l", filter=map_mode)
        @fl.add("right", filter=map_mode)
        def _(event):
            self.flow_map_left += 8
            event.app.invalidate()

        # -- objects
        ob = per_view["objects"]
        add_list_moves(ob, lambda: self.object_cursor,
                       lambda v: (setattr(self, "object_cursor", v), setattr(self, "attr_cursor", 0)),
                       lambda: len(self.object_rows))

        @ob.add("]")
        @ob.add("l")
        @ob.add("right")
        def _(event):
            if self.object_rows:
                n = len(self._timelines(self.object_rows[self.object_cursor]))
                self.attr_cursor = min(self.attr_cursor + 1, max(n - 1, 0))

        @ob.add("[")
        @ob.add("h")
        @ob.add("left")
        def _(event):
            self.attr_cursor = max(self.attr_cursor - 1, 0)

        @ob.add("enter", filter=has_events)
        def _(event):
            if not self.object_rows:
                return
            pid = self.object_rows[self.object_cursor]
            lane = self.flow_lane_of.get(pid)
            if lane is None:
                if not self.flow_collapse:
                    return
                # A coroutine folded into its task: open the expanded view.
                self.flow_collapse = False
                self._rebuild_flow()
                self._index_lanes()
                lane = self.flow_lane_of.get(pid)
                if lane is None:
                    return
            timelines = self._timelines(pid)
            attr = timelines[self.attr_cursor][0] if timelines and self.attr_cursor < len(timelines) else None
            history = [h for h in self._object_history(pid) if attr is None or h[1] == attr]
            target = history[0][0] if history else self.trace.participants[pid].first_event
            self.flow_lane = lane
            self.flow_focus = True
            if self.filter_text:
                self.filter_text = ""
            self._apply_filter()
            self.flow_cursor = max(bisect_right(self.flow_ids, target) - 1, 0)
            self.view = "flow"

        # -- profile
        pr = per_view["profile"]
        add_list_moves(pr, lambda: self.profile_cursor,
                       lambda v: setattr(self, "profile_cursor", v), lambda: len(self.profile_rows))

        @pr.add("s")
        def _(event):
            i = PROFILE_SORTS.index(self.profile_sort)
            self.profile_sort = PROFILE_SORTS[(i + 1) % len(PROFILE_SORTS)]
            self._sort_profile()
            self.profile_cursor = 0

        @pr.add("enter")
        def _(event):
            rows = self.profile_rows
            if rows and rows[self.profile_cursor].nodes:
                if self.filter_text:
                    self.filter_text = ""
                    self._apply_filter()
                self._select_node(rows[self.profile_cursor].nodes[0])
                self.view = "tree"

        # -- source heat map
        sc = per_view["source"]
        add_list_moves(sc, lambda: self.source_cursor,
                       lambda v: setattr(self, "source_cursor", v),
                       lambda: len(self._source_lines(self.source_file)[0]) if self.source_file else 0)

        @sc.add("]")
        @sc.add("l")
        @sc.add("right")
        def _(event):
            self._source_cycle(+1)

        @sc.add("[")
        @sc.add("h")
        @sc.add("left")
        def _(event):
            self._source_cycle(-1)

        @sc.add("enter")
        def _(event):
            ids = self._source_events_at_line()
            if ids:
                self._goto_event(ids[0])
                self.view = "steps"

        @sc.add("o")
        def _(event):
            ids = self._source_events_at_line()
            if ids:
                self._goto_event(ids[0])
                self._open_value()
                self._focus_main(event.app)

        # -- memory
        mm = per_view["memory"]
        add_list_moves(mm, lambda: self.memory_cursor,
                       lambda v: setattr(self, "memory_cursor", v),
                       lambda: len(self.memory_rows))

        @mm.add("enter")
        def _(event):
            if not self.memory_rows:
                return
            stat = self.memory_rows[self.memory_cursor]
            for i, e in enumerate(self.trace.events):
                node = self.trace.nodes[e.node]
                line = e.lines[-1] if e.lines else 0
                if node.filename == stat.filename and line == stat.line:
                    self._goto_event(i)
                    self.view = "steps"
                    return
            self._source_set_file(stat.filename)
            if self.source_file == stat.filename:
                self.source_cursor = min(max(stat.line - 1, 0), max(len(self._source_lines(stat.filename)[0]) - 1, 0))
                self.view = "source"

        # -- flame graph
        fm = per_view["flame"]
        add_list_moves(fm, lambda: self.flame_cursor,
                       lambda v: setattr(self, "flame_cursor", v),
                       lambda: len(self.flame_rows))

        # -- OS audit / syscall view
        osk = per_view["os"]
        add_list_moves(osk, lambda: self.os_cursor,
                       lambda v: setattr(self, "os_cursor", v),
                       lambda: len(self.os_rows))

        @osk.add("enter")
        def _(event):
            if not self.os_rows:
                return
            item = self.os_rows[self.os_cursor]
            if 0 <= item.step < len(self.trace.events):
                self._goto_event(item.step)
                self.view = "steps"
            else:
                self.message = "this OS event has no nearby Python step"

        # -- CPython/native C stacks
        csk = per_view["cstacks"]
        add_list_moves(csk, lambda: self.c_cursor,
                       lambda v: setattr(self, "c_cursor", v),
                       lambda: len(self.c_rows))

        @csk.add("enter")
        def _(event):
            if not self.c_rows:
                return
            sample = self.c_rows[self.c_cursor]
            if 0 <= sample.step < len(self.trace.events):
                self._goto_event(sample.step)
                self.view = "steps"
            else:
                self.message = "this C-stack sample has no nearby Python step"

        searching = Condition(lambda: self.searching)
        return merge_key_bindings(
            [
                ConditionalKeyBindings(search, searching),
                ConditionalKeyBindings(sett, in_settings & ~searching),
                ConditionalKeyBindings(
                    merge_key_bindings(
                        [common]
                        + [
                            ConditionalKeyBindings(
                                kb, Condition(lambda name=name: self.view == name and not self._overlay())
                            )
                            for name, kb in per_view.items()
                        ]
                    ),
                    ~searching,
                ),
            ]
        )

    def _select_node(self, node_id: int) -> None:
        """Unfold the node's ancestors and put the tree cursor on it."""
        nodes = self.trace.nodes
        if self.tree_keep is not None and node_id not in self.tree_keep:
            self.filter_text = ""
            self._apply_filter()
        parent = nodes[node_id].parent
        changed = False
        while parent is not None:
            if parent not in self.expanded:
                self.expanded.add(parent)
                changed = True
            parent = nodes[parent].parent
        if changed:
            self._rebuild_tree_rows()
        for row, (nid, _) in enumerate(self.tree_rows):
            if nid == node_id:
                self.tree_cursor = row
                return
