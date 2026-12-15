"""Source heat map, memory, flame graph, history, annotations and links."""

from __future__ import annotations

import uuid

import pytest
from prompt_toolkit.input import create_pipe_input

from conftest import ROOT, load, needs_312

pytestmark = needs_312


def make_viewer(viewer, recorder, screen, trace, settings=None, **kwargs):
    with create_pipe_input() as inp:
        return viewer.TraceViewer(trace, settings=settings or recorder.TraceSettings(),
                                  input=inp, output=screen, **kwargs)


@pytest.fixture
def rich_trace(recorder, kernel_ns):
    settings = recorder.TraceSettings(
        c_calls=True, lines=True, memory=True, watchpoints=["task.state"],
    )
    tracer = recorder.Tracer(settings=settings)
    tracer.start("Kernel().run(main())")
    eval(compile("Kernel().run(main())", "<repl-99>", "eval"), kernel_ns)
    trace = tracer.stop()
    return trace, settings


def test_all_views_and_new_overlays_render(viewer, recorder, rich_trace, screen):
    trace, settings = rich_trace
    v = make_viewer(viewer, recorder, screen, trace, settings)
    for name in viewer.VIEWS:
        v._activate_view(name)
        v._header()
        v._footer()
        v._left_pane()
        v._right_pane()
    v.show_settings = True
    v._single_pane()
    v.show_settings = False
    v.show_help = True
    v._single_pane()
    v.show_help = False
    v.show_history = True
    v._single_pane()
    v.show_history = False
    v._activate_view("steps")
    v._open_value()
    assert v.show_value
    v._single_pane()


def test_viewing_does_not_mutate_the_original(viewer, recorder, kernel_ns, screen):
    settings = recorder.TraceSettings(c_calls=True)
    tracer = recorder.Tracer(settings=settings)
    tracer.start("Kernel().run(main())")
    eval(compile("Kernel().run(main())", "<repl-99>", "eval"), kernel_ns)
    trace = tracer.stop()
    raw = " ".join(e.value for e in trace.events)
    assert "Task#" in raw
    v = make_viewer(viewer, recorder, screen, trace, settings)
    assert any("Task(tid=1)" in e.value for e in v.trace.events)
    assert "Task#" in " ".join(e.value for e in trace.events), "history keeps internal labels"
    v.bookmarks.add(1)
    v.notes[1] = "kept"
    v._sync_annotations()
    assert trace.bookmarks == (1,)
    assert trace.notes == {1: "kept"}


def test_real_keybindings_for_bookmark_and_kind(viewer, recorder, rich_trace, screen):
    trace, settings = rich_trace
    with create_pipe_input() as inp:
        v = viewer.TraceViewer(trace, settings=settings, input=inp, output=screen)
        inp.send_text("3B.q")   # Steps, bookmark, next event kind, quit
        v.app.run(handle_sigint=False)
        assert v.view == "steps"
        assert v.bookmarks, "B must bookmark even though b is the bytecode toggle"
        assert v.kind_filter == "call"
    v._sync_annotations()
    assert trace.bookmarks


def test_regex_filter_kind_marks_and_goto(viewer, recorder, rich_trace, screen):
    trace, settings = rich_trace
    v = make_viewer(viewer, recorder, screen, trace, settings)
    total = len(v.step_ids)
    v.filter_text = "handle"
    v._apply_filter()
    assert len(v.step_ids) < total
    v.filter_text = "("  # invalid regex falls back to a literal search
    v._apply_filter()
    v.filter_text = ""
    v.kind_filter = "call"
    v._apply_filter()
    assert v.step_ids and all(v.trace.events[i].kind == "call" for i in v.step_ids)
    v.kind_filter = None
    v._apply_filter()
    target = v.step_ids[-1]
    v.bookmarks.add(target)
    v.marks_only = True
    v._apply_filter()
    assert target in v.step_ids
    assert all(v.trace.events[i].marks or i in v.bookmarks for i in v.step_ids)
    v.marks_only = False
    v.filter_text = ""
    v._apply_filter()
    v._goto_spec("50%")
    assert v.view == "steps" and v.step_ids
    v._goto_spec("2")
    assert v.step_ids[v.step_cursor] == 1
    v._goto_spec("1ms")
    v._goto_spec("not a destination")
    assert "cannot parse" in v.message


def test_value_pager_and_history_pane(viewer, recorder, rich_trace, screen):
    trace, settings = rich_trace
    v = make_viewer(viewer, recorder, screen, trace, settings, history=[trace, trace], history_index=1)
    v._activate_view("steps")
    v._open_value()
    assert v.value_text
    v._value_pane()
    v.show_history = True
    v.history_cursor = 0
    text = "".join(t for _, t in v._history_pane())
    assert "Trace history" in text and "current" in text
    v.history_cursor = 1
    assert v.history[1] is trace


def test_source_heat_map(viewer, recorder, rich_trace, screen):
    trace, settings = rich_trace
    v = make_viewer(viewer, recorder, screen, trace, settings)
    v._activate_view("source")
    assert v.source_file
    stats = v._line_stats(v.source_file)
    assert stats and any(item[0] > 0 for item in stats.values())
    v.source_cursor = max(stats)
    v._source_pane()
    v._source_details()
    v._source_cycle(+1)
    assert v.source_file in v.source_files


def test_library_stub_can_be_focused(viewer, recorder, screen):
    import json
    settings = recorder.TraceSettings(library_stubs=True)
    tracer = recorder.Tracer(settings=settings)
    tracer.start("json.loads")
    json.loads('{"a": 1}')
    trace = tracer.stop()
    v = make_viewer(viewer, recorder, screen, trace, settings)
    v._activate_view("tree")
    node = next(n for n in trace.nodes if n.stub)
    v.tree_cursor = next(row for row, (nid, _) in enumerate(v.tree_rows) if nid == node.id)
    assert v._focusable_node().stub
    pattern = v._module_pattern(node.filename)
    v.settings.focus_on(pattern)
    assert "json" in v.settings.focus
    v._tree_lines()
    v._node_details()


def test_flow_hides_library_stubs_by_default(viewer, recorder, screen):
    import json
    ns = {"__name__": "__main__", "json": json}
    exec(compile("def wrapper():\n    return json.loads('{\"a\": 1}')\n",
                 "<repl-104>", "exec"), ns)
    settings = recorder.TraceSettings(library_stubs=True)
    tracer = recorder.Tracer(settings=settings)
    tracer.start("wrapper()")
    ns["wrapper"]()
    trace = tracer.stop()
    v = make_viewer(viewer, recorder, screen, trace, settings)
    v._activate_view("flow")
    v._apply_filter()
    assert not v.flow_show_library
    assert v.flow_lanes
    assert all(not trace.nodes[trace.events[i].node].stub for i in v.flow_ids)
    lanes_before = len(v.flow_lanes)
    v._flow_toggle_library()
    assert v.flow_show_library
    assert any(trace.nodes[trace.events[i].node].stub for i in v.flow_ids)
    assert len(v.flow_lanes) > lanes_before
    v._flow_toggle_library()
    assert not v.flow_show_library
    assert all(not trace.nodes[trace.events[i].node].stub for i in v.flow_ids)


def test_flow_changes_only_and_next_change_switches_lifeline(viewer, recorder, rich_trace, screen):
    trace, settings = rich_trace
    v = make_viewer(viewer, recorder, screen, trace, settings)
    v._activate_view("flow")
    v._apply_filter()
    assert len([e for e in trace.events if e.changed]) >= 2
    all_count = len(v.flow_ids)
    v._flow_toggle_changes()
    assert v.flow_changes_only and v.flow_ids
    assert len(v.flow_ids) < all_count
    assert all(trace.events[i].changed for i in v.flow_ids)
    v.flow_cursor = 0
    v._goto_flow_change(+1)
    if len(v.flow_ids) > 1:
        assert v.flow_cursor == 1
    event = trace.events[v.flow_ids[v.flow_cursor]]
    changed_lanes = {v.flow_lane_of[pid] for pid in event.changed if pid in v.flow_lane_of}
    if changed_lanes and not v.flow_focus:
        assert v.flow_lane in changed_lanes
    v._flow_toggle_changes()
    assert not v.flow_changes_only
    assert len(v.flow_ids) == all_count


def test_flow_keys_toggle_library_and_changes(viewer, recorder, screen):
    import json
    ns = {"__name__": "__main__", "json": json}
    exec(compile("def wrapper():\n    return json.loads('{\"a\": 1}')\n",
                 "<repl-105>", "exec"), ns)
    settings = recorder.TraceSettings(library_stubs=True)
    tracer = recorder.Tracer(settings=settings)
    tracer.start("wrapper()")
    ns["wrapper"]()
    trace = tracer.stop()
    with create_pipe_input() as inp:
        v = viewer.TraceViewer(trace, settings=settings, input=inp, output=screen)
        inp.send_text("4uCq")
        v.app.run(handle_sigint=False)
    assert v.view == "flow"
    assert v.flow_show_library
    assert v.flow_changes_only


def test_memory_view(viewer, recorder, rich_trace, screen):
    trace, settings = rich_trace
    assert trace.memory is not None
    v = make_viewer(viewer, recorder, screen, trace, settings)
    v._activate_view("memory")
    assert v.memory_rows
    v._memory_lines()
    v._memory_details()


def test_flow_final_return_targets_the_prompt(viewer, recorder, screen, record):
    # No outer frame is recorded here, so the module's final return goes back
    # to the pseudo "prompt" lifeline (index -1).
    _, trace = record("1 + 1", {"__name__": "__main__"})
    v = make_viewer(viewer, recorder, screen, trace)
    v.flow_collapse = True
    v._rebuild_flow()
    v._index_lanes()
    v._apply_filter()
    target = next(i for i, e in enumerate(trace.events)
                  if e.kind == "return" and trace.nodes[e.node].name == "<module>")
    assert v.flow_rows[target].dst == -1
    assert target in v.flow_ids
    v.flow_cursor = v.flow_ids.index(target)
    text = "".join(t for _, t in v._flow_message_pane())
    assert "the prompt" in text


def test_history_navigation_and_failed_marker(viewer, recorder, rich_trace, screen, record):
    trace, settings = rich_trace
    other = recorder.Tracer()
    other.start("other")
    other_trace = other.stop()
    with create_pipe_input() as inp:
        v = viewer.TraceViewer(trace, settings=settings, input=inp, output=screen,
                               history=[other_trace, trace], history_index=1)
        inp.send_text("Hjqq")
        v.app.run(handle_sigint=False)
        assert v.history_cursor == 0, "j moves down the newest-first list"
    # A command that catches its own exception did not fail.
    ns = {"__name__": "__main__"}
    exec(compile(
        "def boom():\n    raise ValueError('x')\n"
        "def caught():\n    try:\n        boom()\n    except ValueError:\n        return 'ok'\n",
        "<repl-103>", "exec"), ns)
    _, caught_trace = record("caught()", ns)
    v2 = make_viewer(viewer, recorder, screen, caught_trace, settings,
                     history=[caught_trace], history_index=0)
    v2.show_history = True
    text = "".join(t for _, t in v2._history_pane())
    assert "FAILED" not in text


def test_viewer_exports_include_current_annotations(viewer, recorder, rich_trace, screen):
    trace, settings = rich_trace
    v = make_viewer(viewer, recorder, screen, trace, settings)
    v._activate_view("steps")
    v.bookmarks.add(v.step_ids[0])
    v.notes[v.step_ids[0]] = "exported note"
    folder = ROOT / f"_lens_viewer_export_{uuid.uuid4().hex}"
    folder.mkdir()
    try:
        html = folder / "report.html"
        v._export_current("html", str(html))
        text = html.read_text(encoding="utf-8")
        assert "exported note" in text and "Walkthrough" in text
        data = folder / "trace.json"
        v._export_current("json", str(data))
        loaded = load("trace_store").load_trace(data)
        assert loaded.notes and "exported note" in loaded.notes.values()
    finally:
        import shutil
        shutil.rmtree(folder, ignore_errors=True)


def test_settings_rows_show_new_options(viewer, recorder, rich_trace, screen):
    trace, settings = rich_trace
    settings.focus_on("json")
    settings.add_watch("task.state")
    settings.tracepoint("Kernel.spawn")
    settings.stop_when("task.state == 'done'")
    settings.add("Kernel.handle")
    v = make_viewer(viewer, recorder, screen, trace, settings)
    rows = v._settings_rows()
    kinds = {kind for kind, _ in rows}
    assert {"focus", "watch", "tracepoint", "stop", "suppress"} <= kinds
    v.show_settings = True
    text = "".join(t for _, t in v._settings_pane())
    assert "mode:" in text and "watch expression" in text


def test_sampling_trace_summary_flame_and_speedscope(screen):
    recorder = load("trace_recorder")
    session_module = load("trace_session")
    viewer = load("trace_viewer")
    store = load("trace_store")
    s = session_module.TraceSession(
        recorder.TraceSettings(mode="sample", sample_interval_ms=1.0),
        history=2, history_dir=None, autosave=False,
    )

    def work():
        import time
        time.sleep(0.08)
        return 1

    _, trace = s.run(work)
    assert trace.sampling is not None
    v = make_viewer(viewer, recorder, screen, trace, s.settings)
    assert v._summary_lines()
    v._activate_view("flame")
    assert v.flame_rows
    v._flame_lines()
    v._flame_details()
    doc = load("trace_sampling").to_speedscope(trace.sampling)
    assert doc["profiles"][0]["samples"]
    html = store.export_html(trace, str(__import__("pathlib").Path(__file__).with_name("_sample_tmp.html")))
    text = open(html, encoding="utf-8").read()
    assert "Sampling" in text
    __import__("pathlib").Path(html).unlink()


def test_thread_lanes_and_asyncio_wait_graph(viewer, recorder, screen):
    ns = {"__name__": "__main__"}
    exec(compile(
        "import asyncio, threading\n"
        "async def worker():\n"
        "    await asyncio.sleep(0.02)\n"
        "async def main():\n"
        "    t = asyncio.create_task(worker(), name='child')\n"
        "    await t\n"
        "def thread_job():\n"
        "    return 1\n"
        "def run():\n"
        "    th = threading.Thread(target=thread_job, name='worker-thread')\n"
        "    th.start(); th.join()\n"
        "    asyncio.run(main())\n", "<repl-100>", "exec"), ns)
    tracer = recorder.Tracer(settings=recorder.TraceSettings(lines=True))
    tracer.start("run()")
    eval(compile("run()", "<repl-100>", "eval"), ns)
    trace = tracer.stop()
    assert any(lane.thread and "worker-thread" in lane.thread for lane in viewer.build_timeline(trace, "run()"))
    v = make_viewer(viewer, recorder, screen, trace, recorder.TraceSettings())
    assert v.multi_thread
    assert v.causality.edges
    v._activate_view("timeline")
    v._timeline_lines()
    v._lane_details()
    assert any("Thread" in label for label in trace.threads)


def test_observed_thread_wait(viewer, recorder, screen):
    ns = {"__name__": "__main__"}
    exec(compile(
        "import threading, time\n"
        "def holder(lock, ready):\n"
        "    lock.acquire()\n"
        "    ready.set()\n"
        "    time.sleep(0.05)\n"
        "    lock.release()\n"
        "def run():\n"
        "    lock = threading.Lock()\n"
        "    ready = threading.Event()\n"
        "    t = threading.Thread(target=holder, args=(lock, ready), name='holder')\n"
        "    t.start(); ready.wait(); lock.acquire(); lock.release(); t.join()\n",
        "<repl-102>", "exec"), ns)
    tracer = recorder.Tracer(settings=recorder.TraceSettings(c_calls=True, lines=True))
    tracer.start("run()")
    eval(compile("run()", "<repl-102>", "eval"), ns)
    trace = tracer.stop()
    waits = viewer.build_thread_waits(trace)
    assert any("acquire" in w.function for w in waits)
    v = make_viewer(viewer, recorder, screen, trace, recorder.TraceSettings(c_calls=True))
    v._activate_view("timeline")
    # Select the lane for the thread that blocked on the lock.
    v.lane_cursor = next(i for i, lane in enumerate(v.lanes) if lane.thread == waits[0].waiter)
    v._lane_details()


def test_exception_viewer_links_to_trace(screen):
    recorder = load("trace_recorder")
    exception_viewer = load("exception_viewer")
    ns = {"__name__": "__main__"}
    exec(compile("def boom():\n    raise ValueError('bad')\n", "<repl-101>", "exec"), ns)
    tracer = recorder.Tracer(settings=recorder.TraceSettings())
    tracer.start("boom()")
    try:
        eval(compile("boom()", "<repl-101>", "eval"), ns)
    except ValueError as error:
        exc = error
    finally:
        trace = tracer.stop()
    with create_pipe_input() as inp:
        ev = exception_viewer.ExceptionViewer(exc, trace=trace, input=inp, output=screen)
        assert "TRACE available" in "".join(t for _, t in ev._header())
        assert "open trace" in "".join(t for _, t in ev._footer())
        ev._frame_pane()
    # The trace viewer's matching helper points F9 at the failing step.
    for viewer in (load("trace_viewer"),):
        v = make_viewer(viewer, recorder, screen, trace, recorder.TraceSettings(),
                        exception=exc, jump_to_exception=True)
        assert v.view == "steps"
        assert v.step_ids
        v2 = make_viewer(viewer, recorder, screen, trace, recorder.TraceSettings(),
                         jump_name="boom", jump_line=2)
        assert v2.view == "steps"
        assert trace.nodes[v2.trace.events[v2.step_ids[v2.step_cursor]].node].name == "boom"
