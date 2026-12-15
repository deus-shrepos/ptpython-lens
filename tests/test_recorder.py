"""The recorder: events, recording levels, suppression and object tracking."""

from __future__ import annotations

import asyncio
import json
import sys
from collections import Counter

import pytest

from conftest import needs_312

pytestmark = needs_312

USER_CODE = '''
import asyncio

def fib(n):
    return n if n < 2 else fib(n - 1) + fib(n - 2)

def boom():
    raise ValueError("bad")

def caught():
    try:
        boom()
    except ValueError:
        return "ok"

async def fetch(name, delay):
    await asyncio.sleep(delay)
    return name.upper()

async def gather_two():
    task = asyncio.create_task(fetch("b", 0.005), name="fetch-b")
    return await fetch("a", 0.01), await task
'''


def user_ns():
    ns = {"__name__": "__main__"}
    exec(compile(USER_CODE, "<repl-1>", "exec"), ns)
    return ns


def test_call_tree_and_results(record):
    result, trace = record("fib(4)", user_ns())
    assert result == 3
    names = [n.name for n in trace.nodes]
    assert names.count("fib") == 9
    root = trace.nodes[trace.roots[0]]
    assert root.name == "<module>" and root.result == "3"
    assert trace.internal_errors == 0


def test_exception_is_recorded_and_caught(record):
    result, trace = record("caught()", user_ns())
    assert result == "ok"
    boom = next(n for n in trace.nodes if n.name == "boom")
    assert boom.exception == "ValueError: bad"
    received = [e for e in trace.events if e.kind == "raise" and e.origin is not None]
    assert received and trace.nodes[received[0].node].name == "caught"


def test_asyncio_tasks_and_snapshots(record):
    result, trace = record("asyncio.run(gather_two())", user_ns())
    assert result == ("A", "B")
    tasks = {n.task for n in trace.nodes if n.name == "fetch"}
    assert "fetch-b" in tasks
    snapshots = [e.tasks for e in trace.events if e.tasks]
    assert snapshots, "a task snapshot is taken when a task yields to the loop"
    assert any(st.name == "fetch-b" for snap in snapshots for st in snap)


def test_kernel_objects_and_changes(record, kernel_ns):
    result, trace = record("Kernel().run(main())", kernel_ns)
    assert result == 30
    objects = {p.label for p in trace.participants if p.kind == "object"}
    assert {"Kernel#1", "Task#1", "Task#2"} <= objects
    task1 = next(p for p in trace.participants if p.label == "Task#1")
    states = [c.new for c in trace.changes if c.participant == task1.id and c.attr == "state"]
    assert states[0] == "'ready'" and states[-1] == "'done'"
    assert "'joining'" in states
    assert ("Kernel.spawn", "task") in task1.held_as


def test_recording_levels(record, kernel_ns):
    _, calls = record("Kernel().run(main())", kernel_ns)
    _, detail = record("Kernel().run(main())", kernel_ns, c_calls=True, lines=True, bytecode=True)
    kinds = Counter(e.kind for e in detail.events)
    assert "ccall" not in Counter(e.kind for e in calls.events)
    assert kinds["ccall"] and kinds["line"] and kinds["op"]
    send = [e for e in detail.events if e.kind == "ccall" and e.value.startswith("coroutine.send")]
    assert send and send[0].dur_ns is not None
    assert detail.levels == ("calls", "C calls", "lines", "bytecode")


def test_lines_attribute_changes_to_statements(record, kernel_ns):
    _, trace = record("Kernel().run(main())", kernel_ns, lines=True)
    import linecache

    statements = {
        linecache.getline(trace.nodes[c.during].filename, c.line).strip()
        for c in trace.changes if c.attr == "state"
    }
    assert 'task.state = "running"' in statements


def test_suppress_function_and_subtree(record, kernel_ns):
    result, trace = record("Kernel().run(main())", kernel_ns, suppress=["Kernel.handle"])
    assert result == 30, "suppressed code still runs"
    assert not any(n.name == "Kernel.handle" for n in trace.nodes)
    assert trace.suppressed == {"Kernel.handle": 4}


def test_suppress_statement_location(record, kernel_ns):
    import inspect

    lines, start = inspect.getsourcelines(kernel_ns["Kernel"].run)
    offset = next(k for k, text in enumerate(lines) if "self.handle(task, kind, args)" in text)
    filename = kernel_ns["Kernel"].run.__code__.co_filename
    pattern = f"{filename.rsplit('/', 1)[-1]}:{start + offset}"
    _, trace = record("Kernel().run(main())", kernel_ns, suppress=[pattern])
    assert not any(n.name == "Kernel.handle" for n in trace.nodes)
    assert trace.suppressed.get(pattern) == 4


def test_settings_patterns(recorder):
    st = recorder.TraceSettings(suppress=["*.event", "tinyloop.py:42"])
    assert st.function_rule("TinyLoop.event") == "*.event"
    assert st.function_rule("event") is None
    assert st.location_rule("/x/tinyloop.py", 42) == "tinyloop.py:42"
    assert st.location_rule("/x/tinyloop.py", 43) is None


def test_event_cap_truncates(recorder):
    ns = user_ns()
    tracer = recorder.Tracer(settings=recorder.TraceSettings(max_events=50))
    tracer.start("fib(10)")
    assert eval(compile("fib(10)", "<repl-99>", "eval"), ns) == 55
    trace = tracer.stop()
    assert trace.truncated and len(trace.events) == 50
    tracer.start("fib(2)")
    eval(compile("fib(2)", "<repl-99>", "eval"), ns)
    assert not tracer.stop().truncated


def test_asyncio_run_does_not_leak_monitoring(record):
    # A second recording after an asyncio run starts cleanly.
    record("asyncio.run(gather_two())", user_ns())
    result, trace = record("fib(3)", user_ns())
    assert result == 2 and trace.internal_errors == 0
    if sys.version_info < (3, 14):
        asyncio.set_event_loop_policy(None)


def test_watchpoint_marks_value_changes(record):
    # Use real user code on a REPL filename so the line/frames are traced.
    namespace = {"__name__": "__main__"}
    exec(compile("def watch_me():\n    x = 1\n    x = 2\n    x = 3\n    return x\n",
                 "<repl-77>", "exec"), namespace)
    result, trace = record("watch_me()", namespace, lines=True, watchpoints=["x"])
    assert result == 3
    marks = [m for e in trace.events for m in e.marks if m.startswith("watch x:")]
    assert any("1 -> 2" in m for m in marks)
    assert any("2 -> 3" in m for m in marks)
    assert trace.watches == ("x",)
    assert trace.watch_initial["x"] in ("1", "2")


def test_safe_expression_cannot_shadow_builtin_calls(recorder):
    calls = []

    def scope():
        len = lambda value: calls.append(value)  # deliberate shadow
        assert callable(len)
        return recorder.safe_eval("len('abc')", sys._getframe())

    assert scope() == 3
    assert calls == [], "local len must not be called by a condition"
    with pytest.raises(ValueError):
        recorder.compile_condition("eval('1')")


def test_watch_does_not_mix_same_named_locals(record):
    ns = {"__name__": "__main__"}
    exec(compile(
        "def f():\n    x = 1\n    return x\n"
        "def g():\n    x = 2\n    return x\n", "<repl-84>", "exec"), ns)
    _, trace = record("(f(), g())", ns, lines=True, watchpoints=["x"])
    marks = [m for e in trace.events for m in e.marks if m.startswith("watch x:")]
    assert not any("1 -> 2" in m for m in marks)
    assert trace.internal_errors == 0
    assert trace.rule_errors >= 0


def test_tracepoint_condition_and_action(record, recorder):
    namespace = {"__name__": "__main__"}
    exec(compile("def tp(a):\n    return a * 2\n", "<repl-78>", "exec"), namespace)
    _, trace = record("tp(3)", namespace, tracepoints=[recorder.TracePoint("tp", "mark", "a == 3")])
    assert any("point tp if a == 3" in m for e in trace.events for m in e.marks)


def test_tracepoint_pause_handler(recorder):
    ns = {"__name__": "__main__"}
    exec(compile("def tp(a):\n    return a * 2\n", "<repl-83>", "exec"), ns)
    frames = []
    settings = recorder.TraceSettings(tracepoints=[
        recorder.TracePoint("tp", "pause", "a == 2")])
    tracer = recorder.Tracer(settings=settings, pause_handler=frames.append)
    tracer.start("tp(2)")
    eval(compile("tp(2)", "<repl-83>", "eval"), ns)
    trace = tracer.stop()
    assert frames and frames[0].f_code.co_name == "tp"
    assert any("point tp if a == 2" in mark for e in trace.events for mark in e.marks)


def test_stop_condition_ends_recording(record):
    namespace = {"__name__": "__main__"}
    exec(compile("def count():\n    total = 0\n    for i in range(10):\n"
                 "        total += i\n    return total\n", "<repl-79>", "exec"), namespace)
    result, trace = record("count()", namespace, lines=True, stop_conditions=["i == 3"])
    assert result == 45, "stopping the recorder must not stop the code"
    assert trace.stop_reason == "condition: i == 3"
    assert trace.events and trace.events[-1].lines[-1] >= 1


def test_safe_expression_validation(recorder):
    st = recorder.TraceSettings(watchpoints=["len(queue) == 0", "task.state"])
    assert len(st.watchpoints) == 2
    with pytest.raises(ValueError):
        st.add_watch("__import__('os').system('echo nope')")
    with pytest.raises(ValueError):
        st.stop_when("(lambda: 1)()")
    with pytest.raises(ValueError):
        recorder.compile_condition("x.__class__")


def test_threads_are_recorded(record):
    namespace = {"__name__": "__main__"}
    exec(compile(
        "import threading\n"
        "def worker():\n"
        "    x = 0\n"
        "    for i in range(3):\n"
        "        x += i\n"
        "    return x\n"
        "def run():\n"
        "    threads = [threading.Thread(target=worker, name=f'w{i}') for i in range(2)]\n"
        "    for t in threads: t.start()\n"
        "    for t in threads: t.join()\n"
        "    return 1\n", "<repl-80>", "exec"), namespace)
    result, trace = record("run()", namespace, lines=True)
    assert result == 1
    worker_threads = {n.thread for n in trace.nodes if n.name == "worker"}
    assert len(worker_threads) >= 2
    assert len(trace.threads) >= 3
    assert all("Thread" in label or "#" in label for label in trace.threads)


def test_focus_traces_a_library_module(record):
    # json is imported in the caller's namespace for the evaluation.
    ns = {"__name__": "__main__", "json": json}
    result, trace = record("json.loads('{\"a\": [1, 2]}')", ns, focus=["json"])
    assert result == {"a": [1, 2]}
    names = {n.name for n in trace.nodes}
    assert "loads" in names and "JSONDecoder.decode" in names
    assert any(n.filename.endswith(("json/__init__.py", "json\\__init__.py")) for n in trace.nodes)


def test_memory_report(record):
    result, trace = record("bytearray(100_000)", {"__name__": "__main__"}, memory=True)
    assert len(result) == 100_000
    assert trace.memory is not None
    assert trace.memory.stats
    assert any(stat.size > 0 for stat in trace.memory.stats)


def test_wait_for_edge_between_asyncio_tasks(record, viewer):
    namespace = {"__name__": "__main__"}
    exec(compile(
        "import asyncio\n"
        "async def worker():\n"
        "    await asyncio.sleep(0.02)\n"
        "    return 1\n"
        "async def main():\n"
        "    t = asyncio.create_task(worker(), name='child')\n"
        "    await t\n"
        "    return await t\n", "<repl-81>", "exec"), namespace)
    _, trace = record("asyncio.run(main())", namespace, lines=True)
    edges = {(st.name, st.waiting_on_task) for e in trace.events if e.tasks for st in e.tasks}
    assert any(name and target == "child" for name, target in edges)
    causality = viewer.build_causality(trace)
    assert causality.edges and causality.chain


def test_library_stubs_are_call_boundaries(record):
    ns = {"__name__": "__main__", "json": json}
    _, trace = record("json.loads('{\"a\": 1}')", ns, library_stubs=True, lines=True, bytecode=True)
    stubs = [n for n in trace.nodes if n.stub]
    assert {n.name for n in stubs} >= {"loads", "JSONDecoder.decode"}
    stub_ids = {n.id for n in stubs}
    assert all(e.kind in ("call", "return") for e in trace.events if e.node in stub_ids)
    assert all(not e.locals for e in trace.events if e.node in stub_ids)
    assert not any("json" in n.filename and not n.stub for n in trace.nodes)


def test_include_libraries_setting(record):
    ns = {"__name__": "__main__", "json": json}
    _, trace = record("json.loads('{\"a\": 1}')", ns, include_libraries=True)
    assert any(n.name == "loads" for n in trace.nodes)


def test_memory_is_attributed_to_tasks(record):
    _, trace = record("asyncio.run(gather_two())", user_ns(), memory=True)
    assert trace.memory is not None and trace.memory.by_task
    assert any("fetch" in name or "Task" in name for name in trace.memory.by_task)


def test_full_value_kept_for_pager(record):
    namespace = {"__name__": "__main__"}
    exec(compile("def big():\n    return 'x' * 3000\n", "<repl-82>", "exec"), namespace)
    _, trace = record("big()", namespace)
    ret = [e for e in trace.events if e.kind == "return" and trace.nodes[e.node].name == "big"][0]
    assert len(ret.value) < 200
    assert len(ret.full) > 1000
