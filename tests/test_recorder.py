"""The recorder: events, recording levels, suppression and object tracking."""

from __future__ import annotations

import asyncio
from collections import Counter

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
    asyncio.set_event_loop_policy(None)
