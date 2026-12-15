"""Full-screen viewer for a recorded trace (see trace_recorder.py).

Views (keys 1-5, or Tab):

Summary   What happened, in sentences: result, concurrency, where the time
          went, errors and where they were caught, and an outline of calls.
Tree      Every call nested under its caller: total and self time, a bar
          for its share of the run, arguments and outcome.
Steps     Every recorded step in order as a table: time, gap since the
          previous step (slow gaps highlighted), event, task, function and
          value. The side pane shows source, stack, locals (changed values
          marked) and asyncio tasks.
Timeline  One row per asyncio task: when it ran and when it waited.
Profile   Self and total time per function, sortable.

/ filters Steps, Tree and Profile by text. ? shows the glossary.
"""

from __future__ import annotations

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
    }
)

VIEWS = ("summary", "tree", "steps", "flow", "objects", "timeline", "profile")
PROFILE_SORTS = ("self", "total", "calls")
FILTERABLE = ("tree", "steps", "flow", "objects", "profile")
EIGHTHS = " ▏▎▍▌▋▊▉"


# ================================================================ helpers


class _LocalSettings:
    """Suppression rules when the viewer runs without the recorder's settings."""

    _LOCATION = re.compile(r"(.+):(\d+)")

    def __init__(self) -> None:
        self.suppress: list[str] = []
        self.c_calls = self.lines = self.bytecode = False

    def add(self, pattern: str) -> None:
        if pattern.strip() and pattern.strip() not in self.suppress:
            self.suppress.append(pattern.strip())

    def remove(self, pattern: str) -> None:
        if pattern in self.suppress:
            self.suppress.remove(pattern)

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
    lanes: dict[str, Lane] = {}
    previous = None
    for i, e in enumerate(trace.events):
        task = e.task or ""
        lane = lanes.get(task)
        if lane is None:
            lane = lanes[task] = Lane(task, trace.nodes[e.node].name)
        if task == previous and lane.runs:
            run = lane.runs[-1]
            run.end_ns = e.t_ns
            run.last_event = i
        else:
            lane.runs.append(Run(e.t_ns, e.t_ns, i, i, ""))
        lane.runs[-1].waits_on = e.value if e.kind == "yield" else ""
        previous = task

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


def build_flow(trace: Trace, names: Names, collapse: bool) -> tuple[list[FlowLane], list[FlowRow]]:
    """Lay each step out as a row between lifelines.

    With collapse on, every coroutine in an await chain shares the lifeline
    of the task it belongs to: a trap yielded through `trap`, `spawn` and
    `main` is one arrow from that task to whatever drives it. Each time a
    driver (your kernel, or asyncio's loop) starts or resumes a task, a turn
    separator is drawn.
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
        node = nodes[e.node]
        kind = e.kind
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
        rows.append(row)
    return lanes, rows


_RENAMED: set[int] = set()


def rename_trace(trace: Trace, names: Names) -> None:
    """Rewrite internal labels (Task#2) in a trace's values, once."""
    if id(trace) in _RENAMED:
        return
    _RENAMED.add(id(trace))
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
            e.tasks = tuple(type(st)(st.name, st.state, st.coroutines, r(st.waiting_on)) for st in e.tasks)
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
    def __init__(self, trace: Trace, settings=None, input=None, output=None) -> None:
        self.trace = trace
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
        self.searching = False
        self.hidden_events: list[bool] = []
        self._pattern_hits: dict[str, int] = {}
        self.hidden_nodes: set[int] = set()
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
        self.object_rows: list[int] = []
        self.object_cursor = 0
        self.object_top = 0

        self.profile_sort = PROFILE_SORTS[0]
        self.profile_rows: list[FunctionStats] = []
        self.profile_cursor = 0
        self.profile_top = 0

        self._apply_filter()

        self.search_buffer = Buffer(multiline=False)
        self.app: Application[None] = Application(
            layout=self._create_layout(),
            key_bindings=self._create_key_bindings(),
            style=STYLE,
            full_screen=True,
            mouse_support=False,
            input=input,
            output=output,
        )

    # ============================================================ filter

    def _matches(self, *texts: str) -> bool:
        needle = self.filter_text.lower()
        return not needle or any(needle in t.lower() for t in texts)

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
        kinds = self.show.get(view)
        return kinds is None or kinds.get(e.kind, True)

    def _apply_filter(self) -> None:
        t = self.trace
        nodes = t.nodes
        self._compute_hidden()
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
            self.flow_ids = [
                i for i, row in enumerate(self.flow_rows)
                if self._shown("flow", i)
                and (self.flow_show_folded or not row.folded)
                and (not self.flow_focus or self._flow_involves(i, self.flow_lane))
                and self._matches(row.label, lanes[row.dst].label,
                                  lanes[row.src].label if row.src >= 0 else "")
            ]
            self.flow_cursor = max(bisect_right(self.flow_ids, current_flow) - 1, 0)
        # Objects: tracked objects first, then coroutines and generators.
        parts = t.participants
        self.object_rows = [
            p.id for p in sorted(parts, key=lambda p: (p.kind != "object", p.id))
            if p.kind in ("object", "coroutine", "generator", "async generator")
            and self._matches(self.names(p.id), p.type_name, *self.object_states.state_at(p.id, len(t.events)) or ())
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
        flow_view = Condition(lambda: not self._overlay() and self.view == "flow")
        searching = Condition(lambda: self.searching)
        header = Window(FormattedTextControl(self._header), height=1, style="class:header")
        footer = Window(FormattedTextControl(self._footer), height=1, style="class:footer")
        self.search_window = Window(
            BufferControl(self.search_buffer),
            height=1,
            get_line_prefix=lambda line, wrap: [
                ("class:filter", " suppress (e.g. Kernel.handle, *.event, file.py:42): "
                 if self.prompt_mode == "suppress" else " filter: ")],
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
                ConditionalContainer(flow, filter=flow_view),
                ConditionalContainer(VSplit([self.left_window, sep, right]), filter=~single_view & ~flow_view),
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
        out: StyleAndTextTuples = [
            ("bold", f" {self.command}"),
            ("", f"   {duration(self.span_ns)}, {plural(len(self.trace.nodes), 'call')}"
                 f", {plural(len(self.trace.events), 'step')}   "),
        ]
        for i, name in enumerate(VIEWS, 1):
            style = "class:tab.active" if name == self.view and not self.show_help else "class:tab"
            out.append((style, f" {i} {name.capitalize()} "))
        if self.filter_text:
            out.append(("", f"   filter: '{self.filter_text}'"))
        if self.hidden_nodes:
            out.append(("class:hidden", f"   {len(self.hidden_nodes)} calls suppressed (S)"))
        if self.message:
            out.append(("class:filter", f"   {self.message}"))
        return out

    def _footer(self) -> StyleAndTextTuples:
        if self.show_settings:
            return [("", " c l b record C calls / lines / bytecode   a add   d delete   j/k move   S q Esc close")]
        if self.show_help:
            return [("", " ? q Esc close help")]
        keys = {
            "flow": "j/k step  [ ] lifeline  f only it" + (" (on)" if self.flow_focus else "")
                    + "  e " + ("expand chains" if self.flow_collapse else "group by task")
                    + "  r " + ("hide" if self.flow_show_folded else "show") + " trivial  Enter steps",
            "objects": "j/k object  [ ] attribute  Enter show in Flow",
            "summary": "j/k scroll",
            "tree": "j/k move  h/l fold/unfold  E/C all  Enter steps",
            "steps": "j/k step  o over  u out  n/N same call  t tree",
            "timeline": "j/k task  h/l run  Enter steps",
            "profile": f"j/k move  s sort ({self.profile_sort})  Enter tree",
        }[self.view]
        if self.view in ("steps", "flow"):
            keys += "  c s b C calls/lines/bytecode"
        if self.view in ("tree", "steps", "flow", "profile"):
            keys += "  x suppress"
        if self.view in FILTERABLE:
            keys += "  / filter" + ("  Esc clear" if self.filter_text else "")
        return [("", f" {keys}   S settings  ? help  q quit")]

    def _overlay(self) -> bool:
        return self.show_help or self.show_settings

    def _focus_main(self, app) -> None:
        if self._overlay() or self.view == "summary":
            app.layout.focus(self.single_window)
        elif self.view == "flow":
            app.layout.focus(self.flow_window)
        else:
            app.layout.focus(self.left_window)

    def _single_pane(self) -> StyleAndTextTuples:
        if self.show_settings:
            return self._settings_pane()
        if self.show_help:
            return self._help()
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
        }.get(self.view, lambda: [])()

    # ============================================================== help

    def _settings_pane(self) -> StyleAndTextTuples:
        st, t = self.settings, self.trace
        recorded = set(t.levels)
        out: StyleAndTextTuples = [
            ("class:title", " Trace settings\n"),
            ("class:dim", "   Recording options apply to the next recording. Suppressions apply to the next\n"
                          "   recording and hide matching calls in this trace now.\n\n"),
            ("class:title", " Record\n"),
        ]
        rows = [
            ("calls", None, True, "always: calls, returns, yields, resumes, exceptions"),
            ("C calls", "c", st.c_calls, "calls into C code (builtins, deque.append, coroutine.send) with time"),
            ("lines", "l", st.lines, "every statement, with locals; attribute changes per statement"),
            ("bytecode", "b", st.bytecode, "every instruction executed (very detailed, slow)"),
        ]
        for name, key, on, what in rows:
            mark = "[x]" if on else "[ ]"
            note = "  (in this trace)" if name in recorded else ""
            out.append(("class:name" if on else "", f"   {mark} {name:<10}"))
            out.append(("class:filter", f"{key or '':<3}"))
            out.append(("class:dim", f"{what}{note}\n"))
        out.append(("", "\n"))
        out.append(("class:title", " Suppress"))
        out.append(("class:dim", "   a add   d delete\n"))
        if not st.suppress:
            out.append(("class:dim", "   nothing suppressed. Press a, or x on a row in Tree, Steps, Flow or Profile.\n"))
        for k, pattern in enumerate(st.suppress):
            skipped = t.suppressed.get(pattern, 0)
            hidden = self._pattern_hits.get(pattern, 0)
            notes = []
            if skipped:
                notes.append(f"{plural(skipped, 'call')} skipped while recording")
            if hidden:
                notes.append(f"{plural(hidden, 'call')} hidden in this trace")
            line: StyleAndTextTuples = [
                ("class:name", f"   {fit(pattern, 32)}"),
                ("class:dim", "  " + ("; ".join(notes) if notes else "no match in this trace")),
            ]
            if k == self.settings_cursor:
                line = [(f"{sty} class:sel", tx) for sty, tx in line]
            out.extend(line)
            out.append(("", "\n"))
        out.append(("", "\n"))
        out.append(("class:dim", "   Patterns: a function's qualified name (Kernel.handle, TinyLoop.event, *.event,\n"
                                 "   Kernel.*) or a statement's location (tinyloop.py:42, <repl-3>:5), which\n"
                                 "   suppresses the calls made on that line. A suppressed call still runs, and\n"
                                 "   everything it calls is suppressed with it.\n"))
        return out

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

    def _help(self) -> StyleAndTextTuples:
        out: StyleAndTextTuples = [("class:title", " Glossary\n\n")]
        width = max(len(term) for term, _ in P.GLOSSARY) + 3
        for term, meaning in P.GLOSSARY:
            out.append(("class:name", f"  {term:<{width}}"))
            out.append(("", f"{meaning}\n"))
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
        lines.append([("class:dim", " Press 2 for the call tree, 3 to step through, 4 for the timeline, ? for what the words mean.")])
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
        kv("kind", ("", node.kind))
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
        bar_w = max(width - task_w - coro_w - 5, 10)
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
        out: StyleAndTextTuples = [
            ("class:colhead", f" {fit('task', task_w)}  {fit('coroutine', coro_w)}  ".ljust(task_w + coro_w + 5)),
            ("class:dim", "".join(ruler) + "\n"),
            ("", " " * (task_w + coro_w + 5)),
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
            out.append((head_style, f" {fit(lane.task or '-', task_w)}  {fit(lane.coroutine, coro_w)}  "))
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
        kv("alive", ("", f"{self._at(lane.start_ns)} to {self._at(lane.end_ns)}"))
        kv("running", ("class:running", duration(running)), ("class:dim", f"  {percent(running, max(alive, 1))}"))
        kv("waiting", ("class:wait", duration(alive - running)), ("class:dim", f"  {percent(alive - running, max(alive, 1))}"))
        kv("runs", ("", str(len(lane.runs))))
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
        out: StyleAndTextTuples = [
            ("class:colhead", f" {'self':>9} {'self %':>13} {'total':>9} {'calls':>6}  "
                              f"{fit('function', name_w)}  {'defined'}".ljust(width)),
            ("", "\n"),
        ]
        height = self._body_height() - 1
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


    # ============================================================== flow

    def _rebuild_flow(self) -> None:
        old = self.flow_lanes[self.flow_lane].pid if getattr(self, "flow_lanes", None) else None
        self.flow_lanes, self.flow_rows = build_flow(self.trace, self.names, self.flow_collapse)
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
            "   ◆ attribute changed   ── call/resume   ┄┄ return/yield   "
            "┃ on the call stack   • inside one lifeline", width - 1).rstrip() + "\n"))

        height = self._body_height() - self._flow_details_height() - 4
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
                ("class:dim", f" {i + 1:>5} "),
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
            frags.extend(self._change_note(i, max(width - margin - diagram_w - len(label) - 1, 0)))
            if r == self.flow_cursor:
                frags = [(f"{st} class:sel", tx) for st, tx in frags]
            out.extend(frags)
            out.append(("", "\n"))
            used += 1
            r += 1
        if not self.flow_ids:
            out.append(("class:dim", "  no steps match\n"))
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
        dst = lanes[row.dst].label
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
                                   ("class:dim", f"   at step {i + 1}   [ ] other lifeline\n")]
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
        frame = t.nodes[last.node]
        out.append(("class:dim", f"  {status}; in {frame.name}, locals as of step {ids[k] + 1}\n"))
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
        filterable = Condition(lambda: self.view in FILTERABLE and not self.show_help)

        @common.add("q", filter=~helping)
        @common.add("c-c")
        def _(event: KeyPressEvent) -> None:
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
            self.show_settings = False
            self.show_help = not self.show_help

        @common.add("q", filter=helping)
        @common.add("escape", eager=True, filter=helping)
        def _(event):
            self.show_help = self.show_settings = False
            self._focus_main(event.app)

        @common.add("S")
        def _(event):
            self.show_help = False
            self.show_settings = not self.show_settings
            self.settings_cursor = 0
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

        @sett.add("j")
        @sett.add("down")
        def _(event):
            self.settings_cursor = min(self.settings_cursor + 1, max(len(self.settings.suppress) - 1, 0))

        @sett.add("k")
        @sett.add("up")
        def _(event):
            self.settings_cursor = max(self.settings_cursor - 1, 0)

        @sett.add("d")
        def _(event):
            if self.settings.suppress:
                pattern = self.settings.suppress[self.settings_cursor]
                self.settings.remove(pattern)
                self.settings_cursor = max(min(self.settings_cursor, len(self.settings.suppress) - 1), 0)
                self.message = f"no longer suppressing {pattern}"
                self._apply_filter()

        @sett.add("a")
        def _(event):
            self.prompt_mode = "suppress"
            self.searching = True
            self.search_buffer.text = ""
            event.app.layout.focus(self.search_window)

        @common.add("x", filter=~helping)
        def _(event):
            name = self._selected_function()
            if name is None:
                self.message = "select a function first"
                return
            self.settings.add(name)
            self.message = f"suppressed {name}: hidden now and skipped when recording (S to undo)"
            self._apply_filter()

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
            if self.prompt_mode == "suppress":
                if text:
                    self.settings.add(text)
                    self.message = f"suppressing {text}"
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
            self.show_help = self.show_settings = False
            self.view = VIEWS[(VIEWS.index(self.view) + 1) % len(VIEWS)]

        @common.add("s-tab")
        def _(event):
            self.show_help = self.show_settings = False
            self.view = VIEWS[(VIEWS.index(self.view) - 1) % len(VIEWS)]

        for number, name in enumerate(VIEWS, 1):

            @common.add(str(number))
            def _(event, name: str = name) -> None:
                self.show_help = self.show_settings = False
                self.view = name

        def clamp(value: int, size: int) -> int:
            return min(max(value, 0), max(size - 1, 0))

        def add_list_moves(kb: KeyBindings, get, set_, size) -> None:
            moves = {
                ("j",): 1, ("down",): 1, ("k",): -1, ("up",): -1,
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
        def _(event):
            self.summary_top += event.arg

        @s.add("k")
        @s.add("up")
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

        @tr.add("space")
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
        def _(event):
            self.lane_cursor = clamp(self.lane_cursor + 1, len(self.lanes))
            self.run_cursor = 0

        @tl.add("k")
        @tl.add("up")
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

        @fl.add("enter", filter=has_events)
        def _(event):
            if self.flow_ids:
                self._goto_event(self.flow_ids[self.flow_cursor])
                self.view = "steps"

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
