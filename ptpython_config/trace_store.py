"""Trace persistence, history, export and comparison.

Traces are plain dataclasses in trace_recorder.py.  This module turns them into
the on-disk JSON format, keeps recent traces for the viewer and produces
shareable HTML/Markdown reports and before/after diffs.

The file is also usable from the CLI (trace_cli.py) and the pytest plugin, so
it deliberately loads its siblings the same way config.py does.
"""

from __future__ import annotations

import copy
import datetime as _dt
import html
import importlib.util
import json
import linecache
import os
import platform
import sys
import uuid
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

__all__ = [
    "TRACE_FORMAT_VERSION", "trace_to_dict", "trace_from_dict", "trace_to_json",
    "trace_from_json", "save_trace", "load_trace", "TraceStore", "TraceDiff",
    "diff_traces", "export_html", "export_markdown", "default_history_dir",
]

TRACE_FORMAT_VERSION = 1


def _sibling(name: str):
    module_name = f"_ptpython_config_{name}"
    module = sys.modules.get(module_name)
    if module is not None:
        return module
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), f"{name}.py")
    spec = importlib.util.spec_from_file_location(module_name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


R = _sibling("trace_recorder")
S = _sibling("trace_sampling")


# ------------------------------------------------------------------ JSON codec


def _sampling_to_dict(profile) -> dict:
    return {
        "interval_ns": profile.interval_ns,
        "duration_ns": profile.duration_ns,
        "threads": list(profile.threads),
        "dropped": profile.dropped,
        "samples": [
            {
                "t_ns": sample.t_ns,
                "thread": sample.thread,
                "frames": [
                    {"name": f.name, "filename": f.filename, "lineno": f.lineno}
                    for f in sample.frames
                ],
            }
            for sample in profile.samples
        ],
    }


def _sampling_from_dict(data):
    if not data:
        return None
    samples = [
        S.Sample(
            item["t_ns"],
            tuple(S.SampleFrame(f["name"], f["filename"], f["lineno"]) for f in item["frames"]),
            item.get("thread", ""),
        )
        for item in data.get("samples", [])
    ]
    return S.SamplingProfile(
        samples, data.get("interval_ns", 0), data.get("duration_ns", 0),
        tuple(data.get("threads", ())), data.get("dropped", 0),
    )


def trace_to_dict(trace) -> dict:
    """A JSON-safe, versioned representation of a Trace (no code objects)."""
    nodes = []
    for n in trace.nodes:
        nodes.append({
            "id": n.id, "parent": n.parent, "name": n.name,
            "filename": n.filename, "firstlineno": n.firstlineno,
            "kind": n.kind, "args": n.args, "start_ns": n.start_ns,
            "first_event": n.first_event, "children": list(n.children),
            "end_ns": n.end_ns, "result": n.result, "exception": n.exception,
            "task": n.task, "suspensions": n.suspensions, "owner": n.owner,
            "thread": n.thread, "stub": getattr(n, "stub", False),
        })
    events = []
    for e in trace.events:
        events.append({
            "kind": e.kind, "node": e.node, "t_ns": e.t_ns, "value": e.value,
            "stack": list(e.stack), "lines": list(e.lines),
            "locals": [list(item) for item in e.locals], "task": e.task,
            "tasks": None if e.tasks is None else [
                {"name": t.name, "state": t.state,
                 "coroutines": list(t.coroutines), "waiting_on": t.waiting_on,
                 "waiting_on_task": getattr(t, "waiting_on_task", "")}
                for t in e.tasks
            ],
            "origin": e.origin, "changed": list(e.changed), "via": e.via,
            "dur_ns": e.dur_ns, "offset": e.offset, "thread": e.thread,
            "marks": list(e.marks), "full": getattr(e, "full", ""),
        })
    parts = [{
        "id": p.id, "kind": p.kind, "label": p.label, "type_name": p.type_name,
        "first_event": p.first_event, "initial": dict(p.initial),
        "held_as": [list(h) for h in p.held_as],
    } for p in trace.participants]
    changes = [{
        "event": c.event, "participant": c.participant, "attr": c.attr,
        "old": c.old, "new": c.new, "during": c.during, "line": c.line,
    } for c in trace.changes]
    memory = None
    if trace.memory is not None:
        memory = {
            "peak": trace.memory.peak, "current": trace.memory.current,
            "by_task": dict(getattr(trace.memory, "by_task", {})),
            "stats": [
                {"filename": s.filename, "line": s.line,
                 "size": s.size, "count": s.count}
                for s in trace.memory.stats
            ],
        }
    return {
        "version": TRACE_FORMAT_VERSION,
        "source": trace.source,
        "nodes": nodes,
        "events": events,
        "roots": list(trace.roots),
        "start_ns": trace.start_ns,
        "end_ns": trace.end_ns,
        "truncated": trace.truncated,
        "internal_errors": trace.internal_errors,
        "participants": parts,
        "changes": changes,
        "levels": list(trace.levels),
        "suppressed": dict(trace.suppressed),
        "watches": list(trace.watches),
        "watch_initial": dict(trace.watch_initial),
        "stop_reason": trace.stop_reason,
        "rule_errors": getattr(trace, "rule_errors", 0),
        "threads": list(trace.threads),
        "memory": memory,
        "sampling": _sampling_to_dict(trace.sampling) if trace.sampling is not None else None,
        "bookmarks": list(trace.bookmarks),
        "notes": {str(k): v for k, v in trace.notes.items()},
        "sources": {name: list(lines) for name, lines in getattr(trace, "sources", {}).items()},
        "compile_events": [
            {"t_ns": c.t_ns, "dur_ns": c.dur_ns, "filename": c.filename,
             "mode": c.mode, "source_chars": c.source_chars,
             "source_preview": c.source_preview, "bytecode_size": c.bytecode_size,
             "thread": c.thread, "failed": c.failed}
            for c in getattr(trace, "compile_events", ())
        ],
        "os_events": [
            {"t_ns": o.t_ns, "source": o.source, "name": o.name, "args": o.args,
             "result": o.result, "dur_ns": o.dur_ns, "thread": o.thread,
             "node": o.node, "step": o.step}
            for o in getattr(trace, "os_events", ())
        ],
        "c_stacks": None if getattr(trace, "c_stacks", None) is None else {
            "frequency": trace.c_stacks.frequency,
            "source": trace.c_stacks.source,
            "samples": [
                {"t_ns": s.t_ns, "tid": s.tid, "comm": s.comm,
                 "node": s.node, "step": s.step,
                 "frames": [{"name": f.name, "module": f.module,
                             "address": f.address} for f in s.frames]}
                for s in trace.c_stacks.samples
            ],
        },
        "c_stack_error": getattr(trace, "c_stack_error", ""),
        "wall_start_ns": getattr(trace, "wall_start_ns", 0),
    }


def trace_from_dict(data: dict):
    """Reconstruct a Trace.  Code objects are absent after a round-trip."""
    inner = data.get("trace", data)  # accept a bare trace or a store envelope
    nodes = []
    for item in inner.get("nodes", []):
        nodes.append(R.Node(
            id=item["id"], parent=item.get("parent"), name=item["name"],
            filename=item["filename"], firstlineno=item["firstlineno"],
            kind=item["kind"], args=item.get("args", ""),
            start_ns=item["start_ns"], first_event=item["first_event"],
            children=list(item.get("children", ())), end_ns=item.get("end_ns"),
            result=item.get("result"), exception=item.get("exception"),
            task=item.get("task"), suspensions=item.get("suspensions", 0),
            owner=item.get("owner", -1), thread=item.get("thread", ""),
            stub=item.get("stub", False),
        ))
    events = []
    for item in inner.get("events", []):
        tasks = None
        if item.get("tasks") is not None:
            tasks = tuple(R.TaskState(
                t["name"], t["state"], tuple(t.get("coroutines", ())),
                t.get("waiting_on", ""), t.get("waiting_on_task", ""))
                for t in item["tasks"])
        events.append(R.Event(
            kind=item["kind"], node=item["node"], t_ns=item["t_ns"],
            value=item.get("value", ""), stack=tuple(item.get("stack", ())),
            lines=tuple(item.get("lines", ())),
            locals=tuple((a, b) for a, b in item.get("locals", ())),
            task=item.get("task"), tasks=tasks, origin=item.get("origin"),
            changed=tuple(item.get("changed", ())), via=item.get("via", False),
            dur_ns=item.get("dur_ns"), offset=item.get("offset", -1),
            thread=item.get("thread", ""), marks=tuple(item.get("marks", ())),
            full=item.get("full", ""),
        ))
    parts = [R.Participant(
        id=p["id"], kind=p["kind"], label=p["label"], type_name=p["type_name"],
        first_event=p["first_event"], initial=dict(p.get("initial", {})),
        held_as=[tuple(h) for h in p.get("held_as", ())],
    ) for p in inner.get("participants", [])]
    changes = [R.Change(
        c["event"], c["participant"], c["attr"], c.get("old"), c.get("new"),
        c["during"], c.get("line", 0),
    ) for c in inner.get("changes", [])]
    memory = None
    if inner.get("memory") is not None:
        m = inner["memory"]
        memory = R.MemoryReport(
            tuple(R.MemoryStat(s["filename"], s["line"], s["size"], s["count"])
                  for s in m.get("stats", ())),
            m.get("peak", 0), m.get("current", 0),
            dict(m.get("by_task", {})),
        )
    trace = R.Trace(
        source=inner.get("source", ""),
        nodes=nodes, events=events, roots=list(inner.get("roots", ())),
        start_ns=inner.get("start_ns", 0), end_ns=inner.get("end_ns", 0),
        truncated=inner.get("truncated", False),
        internal_errors=inner.get("internal_errors", 0),
        participants=parts, changes=changes,
        levels=tuple(inner.get("levels", ("calls",))),
        suppressed=dict(inner.get("suppressed", {})),
        watches=tuple(inner.get("watches", ())),
        watch_initial=dict(inner.get("watch_initial", {})),
        stop_reason=inner.get("stop_reason"),
        rule_errors=inner.get("rule_errors", 0),
        threads=tuple(inner.get("threads", ())),
        memory=memory,
        sampling=_sampling_from_dict(inner.get("sampling")),
        bookmarks=tuple(inner.get("bookmarks", ())),
        notes={int(k): v for k, v in inner.get("notes", {}).items()},
        sources={name: tuple(lines) for name, lines in inner.get("sources", {}).items()},
        compile_events=[R.CompileEvent(
            c["t_ns"], c["dur_ns"], c["filename"], c.get("mode", ""),
            c.get("source_chars", 0), c.get("source_preview", ""),
            c.get("bytecode_size", 0), c.get("thread", ""), c.get("failed"),
        ) for c in inner.get("compile_events", ())],
        os_events=[R.OsEvent(
            o["t_ns"], o.get("source", ""), o["name"], o.get("args", ""),
            o.get("result", ""), o.get("dur_ns"), o.get("thread", ""),
            o.get("node", -1), o.get("step", -1),
        ) for o in inner.get("os_events", ())],
        c_stacks=None if inner.get("c_stacks") is None else R.CStackProfile(
            samples=[R.CStackSample(
                s["t_ns"], s.get("tid", 0), s.get("comm", ""),
                tuple(R.CFrame(f.get("name", ""), f.get("module", ""),
                               f.get("address", "")) for f in s.get("frames", ())),
                s.get("node", -1), s.get("step", -1),
            ) for s in inner["c_stacks"].get("samples", ())],
            frequency=inner["c_stacks"].get("frequency"),
            source=inner["c_stacks"].get("source", "perf"),
        ),
        c_stack_error=inner.get("c_stack_error", ""),
        wall_start_ns=inner.get("wall_start_ns", 0),
    )
    # A <repl-N> file no longer exists on disk in a new process; make its
    # saved source available to linecache (tracebacks, viewers and exports).
    for filename, lines in trace.sources.items():
        if filename not in linecache.cache:
            linecache.cache[filename] = (sum(map(len, lines)), None, list(lines), filename)
    return trace


def trace_to_json(trace, label: str | None = None, pretty: bool = True) -> str:
    envelope = {
        "format": "ptpython-lens-trace",
        "version": TRACE_FORMAT_VERSION,
        "created_at": _dt.datetime.now(_dt.timezone.utc).isoformat(),
        "label": label or trace.source.splitlines()[0] if trace.source else (label or "command"),
        "python": platform.python_version(),
        "platform": platform.platform(),
        "trace": trace_to_dict(trace),
    }
    return json.dumps(envelope, indent=2 if pretty else None, default=str)


def trace_from_json(text: str):
    return trace_from_dict(json.loads(text))


def save_trace(trace, path: str | os.PathLike, label: str | None = None) -> str:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(trace_to_json(trace, label=label), encoding="utf-8")
    temporary.replace(path)
    return str(path)


def load_trace(path: str | os.PathLike):
    return trace_from_json(Path(path).read_text(encoding="utf-8"))


def default_history_dir() -> Path:
    """Per-user traces directory (LOCALAPPDATA on Windows, XDG otherwise)."""
    if os.name == "nt":
        root = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
        return root / "ptpython-lens" / "traces"
    root = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")
    return root / "ptpython-lens" / "traces"


class TraceStore:
    """A bounded in-memory history, optionally backed by JSON files.

    Only the newest `limit` traces are kept for the viewer.  When `directory`
    is set every trace is saved there; older files can accumulate and can be
    loaded again with load_from_dir().
    """

    def __init__(self, limit: int = 50, directory: str | os.PathLike | None = None,
                 autosave: bool = True) -> None:
        self.limit = max(int(limit), 1)
        self.directory = Path(directory) if directory else None
        self.autosave = autosave
        self.traces: list = []
        self.exceptions: dict[int, BaseException] = {}

    def __len__(self) -> int:
        return len(self.traces)

    def __iter__(self):
        return iter(self.traces)

    def add(self, trace, exception: BaseException | None = None,
            label: str | None = None, save: bool | None = None):
        self.traces.append(trace)
        if exception is not None:
            self.exceptions[id(trace)] = exception
        del self.traces[:-self.limit]
        # Drop exceptions for evicted traces.
        live = {id(t) for t in self.traces}
        self.exceptions = {k: v for k, v in self.exceptions.items() if k in live}
        if self.directory is not None and (self.autosave if save is None else save):
            self._save_one(trace, label)
        return trace

    def _save_one(self, trace, label: str | None) -> str | None:
        if self.directory is None:
            return None
        now = _dt.datetime.now().strftime("%Y%m%d-%H%M%S")
        command = (trace.source.splitlines()[0] if trace.source else "command")[:24]
        safe = "".join(ch if ch.isalnum() or ch in "-_" else "-" for ch in command).strip("-") or "command"
        name = f"{now}-{safe}-{uuid.uuid4().hex[:6]}.json"
        try:
            return save_trace(trace, self.directory / name, label=label)
        except OSError:
            return None

    @property
    def latest(self):
        return self.traces[-1] if self.traces else None

    def get(self, index: int):
        return self.traces[index]

    def clear(self) -> None:
        self.traces.clear()
        self.exceptions.clear()

    def relative(self, trace, offset: int):
        """Neighbour of `trace` in the history (±1), or None."""
        try:
            i = self.traces.index(trace)
        except ValueError:
            return None
        j = i + offset
        return self.traces[j] if 0 <= j < len(self.traces) else None

    def load_from_dir(self, directory: str | os.PathLike | None = None) -> list:
        directory = Path(directory) if directory else self.directory
        if directory is None or not directory.exists():
            return []
        loaded = []
        for path in sorted(directory.glob("*.json")):
            try:
                trace = load_trace(path)
            except Exception:
                continue
            loaded.append(trace)
            self.traces.append(trace)
        del self.traces[:-self.limit]
        return loaded


# --------------------------------------------------------------------- diffs


@dataclass(slots=True)
class TraceDiff:
    before_label: str = ""
    after_label: str = ""
    duration_before: int = 0
    duration_after: int = 0
    added_functions: list[str] = field(default_factory=list)
    removed_functions: list[str] = field(default_factory=list)
    changed_functions: list[tuple[str, int, int, int, int]] = field(default_factory=list)
    added_errors: list[str] = field(default_factory=list)
    removed_errors: list[str] = field(default_factory=list)
    added_marks: list[str] = field(default_factory=list)
    removed_marks: list[str] = field(default_factory=list)
    added_tasks: list[str] = field(default_factory=list)
    removed_tasks: list[str] = field(default_factory=list)
    stop_before: str | None = None
    stop_after: str | None = None

    @property
    def duration_delta(self) -> int:
        return self.duration_after - self.duration_before

    @property
    def empty(self) -> bool:
        return not (
            self.added_functions or self.removed_functions or self.changed_functions
            or self.added_errors or self.removed_errors or self.added_marks
            or self.removed_marks or self.added_tasks or self.removed_tasks
            or self.stop_before != self.stop_after
        )

    def lines(self):
        out = [
            f"Duration: {self.duration_before / 1e6:.2f} ms -> "
            f"{self.duration_after / 1e6:.2f} ms ({self.duration_delta / 1e6:+.2f} ms)"
        ]
        if self.added_functions:
            out.append("Added functions: " + ", ".join(self.added_functions))
        if self.removed_functions:
            out.append("Removed functions: " + ", ".join(self.removed_functions))
        for name, bc, ac, bt, at in self.changed_functions:
            out.append(f"Changed {name}: calls {bc}->{ac}, total {bt / 1e6:.2f}->{at / 1e6:.2f} ms")
        if self.added_errors:
            out.append("New errors: " + "; ".join(self.added_errors))
        if self.removed_errors:
            out.append("No longer raised: " + "; ".join(self.removed_errors))
        if self.added_marks:
            out.append("New marks: " + "; ".join(self.added_marks))
        if self.removed_marks:
            out.append("Missing marks: " + "; ".join(self.removed_marks))
        if self.added_tasks:
            out.append("Added tasks: " + ", ".join(self.added_tasks))
        if self.removed_tasks:
            out.append("Removed tasks: " + ", ".join(self.removed_tasks))
        if self.stop_before != self.stop_after:
            out.append(f"Stop reason: {self.stop_before or 'none'} -> {self.stop_after or 'none'}")
        if self.empty:
            out.append("No structural differences.")
        return out


def diff_traces(before, after) -> TraceDiff:
    """Compare two traces by function identity, errors, marks and tasks."""
    def stats(trace):
        result = {}
        for node in trace.nodes:
            key = (node.filename, node.firstlineno, node.name)
            result.setdefault(key, [0, 0])
            result[key][0] += 1
            if node.duration_ns:
                result[key][1] += node.duration_ns
        return result

    b, a = stats(before), stats(after)
    diff = TraceDiff(
        before_label=before.source.splitlines()[0] if before.source else "",
        after_label=after.source.splitlines()[0] if after.source else "",
        duration_before=before.duration_ns, duration_after=after.duration_ns,
    )
    diff.added_functions = sorted(
        f"{k[2]} ({os.path.basename(k[0])}:{k[1]})" for k in a.keys() - b.keys())
    diff.removed_functions = sorted(
        f"{k[2]} ({os.path.basename(k[0])}:{k[1]})" for k in b.keys() - a.keys())
    for key in sorted(a.keys() & b.keys(), key=lambda k: k[2]):
        bc, bt = b[key]
        ac, at = a[key]
        if bc != ac or bt != at:
            diff.changed_functions.append(
                (f"{key[2]} ({os.path.basename(key[0])}:{key[1]})", bc, ac, bt, at))

    be = Counter(n.exception for n in before.nodes if n.exception)
    ae = Counter(n.exception for n in after.nodes if n.exception)
    diff.added_errors = sorted((ae - be).elements())
    diff.removed_errors = sorted((be - ae).elements())
    bm = Counter(mark for e in before.events for mark in e.marks if not mark.startswith("watch "))
    am = Counter(mark for e in after.events for mark in e.marks if not mark.startswith("watch "))
    diff.added_marks = sorted((am - bm).elements())
    diff.removed_marks = sorted((bm - am).elements())
    btasks = {n.task for n in before.nodes if n.task}
    atasks = {n.task for n in after.nodes if n.task}
    diff.added_tasks = sorted(atasks - btasks)
    diff.removed_tasks = sorted(btasks - atasks)
    diff.stop_before, diff.stop_after = before.stop_reason, after.stop_reason
    return diff


# --------------------------------------------------------------------- export


def _viewer():
    return _sibling("trace_viewer")


def _resolve_trace(trace):
    """Copy, then rewrite internal labels with readable names for display."""
    v = _viewer()
    t = copy.deepcopy(trace)
    states = v.ObjectStates(t)
    names = v.Names(t, states, (t.source.strip().splitlines() or ["the command"])[0])
    v.rename_trace(t, names)
    return t, names


def _esc(value) -> str:
    return html.escape("" if value is None else str(value))


def _source_line(filename: str, line: int) -> str:
    try:
        return linecache.getline(filename, line).strip()
    except Exception:
        return ""


def _html_table(headers, rows) -> str:
    if not rows:
        return "<p class='dim'>nothing</p>"
    head = "".join(f"<th>{_esc(h)}</th>" for h in headers)
    body = "".join(
        "<tr>" + "".join(f"<td>{_esc(c)}</td>" for c in row) + "</tr>" for row in rows)
    return f"<table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>"


def _export_data(trace):
    t, names = _resolve_trace(trace)
    v = _viewer()
    command = (t.source.strip().splitlines() or ["the command"])[0]
    profile = v.build_profile(t, command)
    try:
        flow_lanes, flow_rows = v.build_flow(t, names, True)
    except Exception:
        flow_lanes, flow_rows = [], []
    return t, names, profile, flow_lanes, flow_rows


def _walk_nodes(nodes, roots, hidden=()):
    out = []
    stack = [(root, 0) for root in reversed(roots)]
    while stack:
        nid, depth = stack.pop()
        node = nodes[nid]
        out.append((node, depth))
        stack.extend((child, depth + 1) for child in reversed(node.children))
    return out


def _walkthrough(trace):
    lines = []
    for step in sorted(set(trace.bookmarks) | set(trace.notes)):
        if step < 0 or step >= len(trace.events):
            continue
        e = trace.events[step]
        node = trace.nodes[e.node]
        line = e.lines[-1] if e.lines else 0
        lines.append((step + 1, node.name, f"{node.filename}:{line}",
                      _source_line(node.filename, line), e.value,
                      trace.notes.get(step, "")))
    return lines


def export_html(trace, path: str | os.PathLike, label: str | None = None) -> str:
    """Write one self-contained HTML report with tabs and search."""
    t, names, profile, flow_lanes, flow_rows = _export_data(trace)
    command = (t.source.strip().splitlines() or ["the command"])[0]
    title = label or command
    node_rows = [(n.name, depth, f"{n.duration_ns / 1e6:.2f} ms" if n.duration_ns else "", n.result or n.exception or "", n.filename + ":" + str(n.firstlineno)) for n, depth in _walk_nodes(t.nodes, t.roots)]
    step_rows = []
    for i, e in enumerate(t.events):
        node = t.nodes[e.node]
        line = e.lines[-1] if e.lines else 0
        step_rows.append((i + 1, f"{(e.t_ns - t.events[0].t_ns) / 1e6 if t.events else 0:.2f}", e.kind,
                          ("  " * max(len(e.stack) - 1, 0)) + node.name, e.value,
                          "; ".join(e.marks), str(line), "★" if i in t.bookmarks else ""))
    flow_rows_data = [(i + 1, row.turn, row.kind, row.label) for i, row in enumerate(flow_rows)]
    obj_rows = []
    for p in t.participants:
        if p.kind == "object":
            for c in t.changes:
                if c.participant == p.id:
                    obj_rows.append((names(p.id), c.attr, c.old, c.new, c.event + 1, c.line))
    prof_rows = [(f.name, f.calls, f.self_ns / 1e6, f.total_ns / 1e6, f.location) for f in sorted(profile.functions, key=lambda f: f.self_ns, reverse=True)]
    timeline_rows = []
    seen_tasks = set()
    for e in t.events:
        task = e.task or ""
        if task and task not in seen_tasks:
            seen_tasks.add(task)
            lane_events = [x for x in t.events if x.task == task]
            timeline_rows.append((task, len(lane_events), f"{lane_events[0].t_ns / 1e6:.2f}" if lane_events else "", f"{lane_events[-1].t_ns / 1e6:.2f}" if lane_events else ""))
    mem_rows = []
    if t.memory:
        mem_rows = [(m.filename, m.line, m.size, m.count) for m in t.memory.stats]
    sampling_rows = []
    if t.sampling is not None:
        sampling_rows = [(s.name, s.self_samples, s.self_ns / 1e6, s.total_samples, s.location)
                         for s in _sibling("trace_sampling").summarize_samples(t.sampling)]
    walk_rows = _walkthrough(t)
    compile_rows = [
        (c.filename, c.mode, c.dur_ns / 1e6, c.source_chars, c.bytecode_size,
         c.failed or "", c.source_preview)
        for c in sorted(getattr(t, "compile_events", ()), key=lambda c: c.dur_ns, reverse=True)
    ]
    os_rows = [
        (f"{(o.t_ns - t.start_ns) / 1e6:.2f}", o.source, o.thread, o.name,
         o.args, o.result, f"{o.dur_ns / 1e6:.2f}" if o.dur_ns is not None else "",
         o.step + 1 if o.step >= 0 else "")
        for o in sorted(getattr(t, "os_events", ()), key=lambda o: o.t_ns)
    ]
    tasks_text = ", ".join(sorted({n.task for n in t.nodes if n.task})) or "-"
    compile_total = sum(c.dur_ns for c in getattr(t, "compile_events", ()))
    c_rows = []
    if t.c_stacks is not None:
        for s in sorted(t.c_stacks.samples, key=lambda x: x.t_ns):
            stack = "\n".join(
                f"{f.name} ({f.module})" for f in s.frames)
            leaf = s.frames[-1].name if s.frames else ""
            c_rows.append((
                f"{(s.t_ns - t.start_ns) / 1e6:.2f}", s.tid, s.comm,
                len(s.frames), leaf, stack,
                s.step + 1 if s.step >= 0 else "",
            ))
    summary = f"""
      <p><b>{_esc(command)}</b></p>
      <p>{len(t.nodes)} calls, {len(t.events)} steps,
      {t.duration_ns / 1e6:.2f} ms, {len(t.participants)} participants,
      tasks: {_esc(tasks_text)}</p>
      <p>Stop reason: {_esc(t.stop_reason or 'none')}. Truncated: {t.truncated}.
      Internal errors: {t.internal_errors}. Watches: {_esc(', '.join(t.watches) or 'none')}.</p>
      <p>Bytecode generation: {len(getattr(t, 'compile_events', ()))} compile(s),
      {compile_total / 1e6:.2f} ms.</p>
      <p>OS events: {len(os_rows)} (audit and imported syscalls).</p>
      <p>C stacks: {len(c_rows)} perf sample(s){(f' at {t.c_stacks.frequency} Hz' if t.c_stacks and t.c_stacks.frequency else '')}.
      {_esc(t.c_stack_error) if getattr(t, 'c_stack_error', '') else ''}</p>
    """
    tabs = {
        "Summary": summary,
        "Tree": _html_table(["function", "depth", "total", "outcome", "defined"], node_rows),
        "Steps": _html_table(["#", "ms", "kind", "function", "value", "marks", "line", ""], step_rows),
        "Flow": _html_table(["#", "turn", "kind", "message"], flow_rows_data),
        "Objects": _html_table(["object", "attribute", "was", "now", "step", "line"], obj_rows),
        "Timeline": _html_table(["task", "events", "start ms", "end ms"], timeline_rows),
        "Profile": _html_table(["function", "calls", "self ms", "total ms", "location"], prof_rows),
        "Memory": _html_table(["file", "line", "bytes", "count"], mem_rows),
        "Sampling": _html_table(["function", "self samples", "self ms", "total samples", "location"], sampling_rows),
        "Compile": _html_table(["file", "mode", "ms", "chars", "bytecode bytes", "error", "preview"], compile_rows),
        "OS": _html_table(["ms", "kind", "thread", "name", "args", "result", "ms", "nearest step"], os_rows),
        "C stacks": _html_table(["ms", "tid", "process", "frames", "leaf", "stack", "nearest step"], c_rows),
        "Walkthrough": _html_table(["step", "function", "location", "source", "value", "note"], walk_rows),
    }
    buttons = "".join(f"<button data-tab='{_esc(name)}'>{_esc(name)}</button>" for name in tabs)
    sections = "".join(
        f"<section id='tab-{_esc(name)}'><h2>{_esc(name)}</h2>{content}</section>"
        for name, content in tabs.items())
    document = f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<title>ptpython-lens: {_esc(title)}</title>
<style>
body {{ font: 14px ui-monospace, Consolas, monospace; margin: 24px; color: #ddd; background: #171a21; }}
h1 {{ font-size: 20px; }} h2 {{ font-size: 16px; }}
nav button {{ margin: 2px; padding: 5px 9px; background: #2b3040; color: #ddd; border: 1px solid #444; cursor: pointer; }}
nav button.active {{ background: #5a4a18; border-color: #d7af5f; }}
section {{ display: none; }} section.active {{ display: block; }}
table {{ border-collapse: collapse; width: 100%; }}
th, td {{ border: 1px solid #333; padding: 3px 6px; text-align: left; vertical-align: top; white-space: pre-wrap; }}
th {{ background: #252a36; position: sticky; top: 0; }} .dim {{ color: #888; }}
#search {{ padding: 6px; width: 30em; background: #111; color: #ddd; border: 1px solid #444; }}
</style></head><body>
<h1>ptpython-lens trace: {_esc(title)}</h1>
<p class="dim">exported {_esc(_dt.datetime.now().isoformat(timespec='seconds'))}</p>
<p><input id="search" placeholder="filter rows (substring)"></p>
<nav>{buttons}</nav>
{sections}
<script>
let current = document.querySelector('nav button'); current.classList.add('active');
document.querySelector('section').classList.add('active');
document.querySelectorAll('nav button').forEach(b => b.onclick = () => {{
  document.querySelectorAll('nav button').forEach(x => x.classList.remove('active'));
  document.querySelectorAll('section').forEach(x => x.classList.remove('active'));
  b.classList.add('active');
  document.getElementById('tab-' + b.dataset.tab).classList.add('active');
}});
document.getElementById('search').oninput = (e) => {{
  const q = e.target.value.toLowerCase();
  document.querySelectorAll('section.active tbody tr').forEach(tr => {{
    tr.style.display = tr.textContent.toLowerCase().includes(q) ? '' : 'none';
  }});
}};
</script></body></html>"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(document, encoding="utf-8")
    return str(path)


def export_markdown(trace, path: str | os.PathLike, label: str | None = None) -> str:
    t, names, profile, flow_lanes, flow_rows = _export_data(trace)
    command = (t.source.strip().splitlines() or ["the command"])[0]
    out: list[str] = [f"# ptpython-lens: {label or command}", ""]
    out.append(f"- calls: {len(t.nodes)}")
    out.append(f"- steps: {len(t.events)}")
    out.append(f"- duration: {t.duration_ns / 1e6:.2f} ms")
    out.append(f"- stop reason: {t.stop_reason or 'none'}")
    out.append(f"- watches: {', '.join(t.watches) or 'none'}")
    out += ["", "## Call tree", ""]
    for n, depth in _walk_nodes(t.nodes, t.roots):
        dur = f" — {n.duration_ns / 1e6:.2f} ms" if n.duration_ns else ""
        outcome = f" => {n.result}" if n.result not in (None, "None") else ""
        if n.exception:
            outcome = f" !! {n.exception}"
        out.append(f"{'  ' * depth}- `{n.name}`{dur}{outcome}")
    out += ["", "## Profile", "", "| function | calls | self ms | total ms |", "|---|---:|---:|---:|"]
    for f in sorted(profile.functions, key=lambda f: f.self_ns, reverse=True):
        out.append(f"| {f.name} | {f.calls} | {f.self_ns / 1e6:.2f} | {f.total_ns / 1e6:.2f} |")
    compiles = sorted(getattr(t, "compile_events", ()), key=lambda c: c.dur_ns, reverse=True)
    if compiles:
        total = sum(c.dur_ns for c in compiles)
        out += ["", "## Bytecode generation", "",
                f"{len(compiles)} compile(s), {total / 1e6:.2f} ms total.", "",
                "| ms | file | mode | chars | bytecode bytes | error | preview |",
                "|---:|---|---|---:|---:|---|---|"]
        for c in compiles:
            out.append(f"| {c.dur_ns / 1e6:.2f} | {c.filename} | {c.mode} | "
                       f"{c.source_chars} | {c.bytecode_size} | {c.failed or ''} | "
                       f"{c.source_preview.replace('|', '/')} |")
    os_events = sorted(getattr(t, "os_events", ()), key=lambda o: o.t_ns)
    if os_events:
        out += ["", "## OS events", "",
                "| source | thread | name | args | result | ms |",
                "|---|---|---|---|---|---:|"]
        for o in os_events:
            duration = f"{o.dur_ns / 1e6:.2f}" if o.dur_ns is not None else ""
            out.append(f"| {o.source} | {o.thread} | {o.name} | "
                       f"{o.args.replace('|', '/')} | {o.result.replace('|', '/')} | {duration} |")
    if t.c_stacks is not None:
        out += ["", "## C stacks", "",
                f"{len(t.c_stacks.samples)} perf sample(s)"
                + (f" at {t.c_stacks.frequency} Hz" if t.c_stacks.frequency else "")
                + (f" — {t.c_stack_error}" if getattr(t, "c_stack_error", "") else ""),
                "", "| ms | tid | process | frames | leaf | stack |",
                "|---:|---:|---|---:|---|---|"]
        for s in sorted(t.c_stacks.samples, key=lambda x: x.t_ns):
            leaf = s.frames[-1].name if s.frames else ""
            stack = " → ".join(f.name for f in reversed(s.frames))
            out.append(
                f"| {(s.t_ns - t.start_ns) / 1e6:.2f} | {s.tid} | {s.comm} | "
                f"{len(s.frames)} | {leaf.replace('|', '/')} | "
                f"{stack.replace('|', '/')} |")
    out += ["", "## Walkthrough", ""]
    walk = _walkthrough(t)
    if not walk:
        out.append("_No bookmarked steps or notes._")
    for step, name, loc, source, value, note in walk:
        out.append(f"{step}. **{name}** ({loc}) `{value}`")
        if source:
            out.append(f"   ```python\n   {source}\n   ```")
        if note:
            out.append(f"   > {note}")
    out += ["", "## Steps", "", "| # | kind | function | value | marks |", "|---:|---|---|---|---|"]
    for i, e in enumerate(t.events):
        node = t.nodes[e.node]
        out.append(f"| {i + 1} | {e.kind} | {node.name} | {str(e.value).replace('|', '/')} | {', '.join(e.marks)} |")
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(out) + "\n", encoding="utf-8")
    return str(path)
