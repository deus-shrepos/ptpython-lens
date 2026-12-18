"""The trace viewer: naming, Flow and Objects models, and rendering every pane."""

from __future__ import annotations

import pytest
from prompt_toolkit.input import create_pipe_input

from conftest import needs_312

pytestmark = needs_312


@pytest.fixture
def kernel_viewer(record, kernel_ns, viewer, recorder, screen):
    settings = recorder.TraceSettings(c_calls=True)
    tracer = recorder.Tracer(settings=settings)
    tracer.start("Kernel().run(main())")
    eval(compile("Kernel().run(main())", "<repl-99>", "eval"), kernel_ns)
    trace = tracer.stop()
    with create_pipe_input() as inp:
        yield viewer.TraceViewer(trace, settings=settings, input=inp, output=screen)


def test_readable_names(kernel_viewer):
    names = {p.label: kernel_viewer.names(p.id) for p in kernel_viewer.trace.participants}
    assert names["Kernel#1"] == "Kernel"
    assert names["Task#1"] == "Task(tid=1)"
    assert names["Task#2"] == "Task(tid=2)"
    values = " ".join(e.value for e in kernel_viewer.trace.events)
    assert "Task#" not in values, "internal labels are rewritten in every value"


def test_flow_groups_await_chains_into_tasks(kernel_viewer):
    labels = [lane.label for lane in kernel_viewer.flow_lanes]
    assert "main · Task(tid=1)" in labels
    assert "worker · Task(tid=2)" in labels
    assert not any(label.startswith("trap") for label in labels)
    assert kernel_viewer.turn_count == 6


def test_flow_expanded_has_a_lifeline_per_coroutine(kernel_viewer):
    kernel_viewer.flow_collapse = False
    kernel_viewer._rebuild_flow()
    labels = [lane.label for lane in kernel_viewer.flow_lanes]
    assert sum(label.startswith("trap") for label in labels) == 4


def test_flow_suppression_drops_empty_lifelines(record, viewer, recorder, screen):
    ns = {"__name__": "__main__"}
    exec(compile(
        "import asyncio\n"
        "async def worker():\n"
        "    await asyncio.sleep(0.02)\n"
        "async def main():\n"
        "    t = asyncio.create_task(worker(), name='child')\n"
        "    await t\n", "<repl-100>", "exec"), ns)
    _, trace = record("asyncio.run(main())", ns, lines=True)
    with create_pipe_input() as inp:
        v = viewer.TraceViewer(
            trace, settings=recorder.TraceSettings(), input=inp, output=screen,
        )
        v._activate_view("flow")
        v._apply_filter()
        assert any("worker" in lane.label for lane in v.flow_lanes)
        v.settings.add("worker")
        v._apply_filter()
        assert not any("worker" in lane.label for lane in v.flow_lanes)
        assert len(v.flow_rows) == len(trace.events)
        v.settings.remove("worker")
        v._apply_filter()
        assert any("worker" in lane.label for lane in v.flow_lanes)


def test_replay_limits_flow_to_history_and_restores(kernel_viewer):
    v = kernel_viewer
    v._activate_view("flow")
    v._apply_filter()
    full = list(v.flow_ids)
    assert len(full) > 4
    v.flow_cursor = len(full) // 2
    start = v.flow_ids[v.flow_cursor]
    v._start_replay()
    try:
        assert v.replay_active and v.replay_playing
        assert v.replay_ids == full
        assert v.replay_pos == len(full) // 2
        assert v._replay_cutoff() == start
        assert v.flow_ids == full[: v.replay_pos + 1]
        header = "".join(text for _, text in v._header())
        footer = "".join(text for _, text in v._footer())
        assert "replay" in header and "P exit" in footer

        v._toggle_replay_play()
        assert not v.replay_playing
        v._toggle_replay_play()
        assert v.replay_playing
        v._advance_replay()
        assert v.replay_pos == len(full) // 2 + 1
        assert v._replay_cutoff() == full[v.replay_pos]
        assert v.flow_ids == full[: v.replay_pos + 1]
        assert len(v.flow_rows) == len(v.trace.events)

        v._toggle_replay_play()
        assert not v.replay_playing
        v._change_replay_speed(1)
        assert v.replay_speed == 2.0
        v._stop_replay()
        assert not v.replay_active
        assert v.flow_ids == full
    finally:
        if v.replay_active:
            v._stop_replay()


def test_replay_timer_advances_and_can_be_cancelled(kernel_viewer, monkeypatch):
    v = kernel_viewer
    v._activate_view("flow")
    v._apply_filter()

    class Handle:
        def __init__(self):
            self.cancelled = False

        def cancel(self):
            self.cancelled = True

    class Loop:
        def __init__(self):
            self.calls = []

        def call_later(self, delay, callback):
            handle = Handle()
            self.calls.append((delay, callback, handle))
            return handle

    loop = Loop()
    monkeypatch.setattr(v.app, "loop", loop, raising=False)
    v.flow_cursor = min(4, max(len(v.flow_ids) - 3, 0))
    v._start_replay()
    try:
        assert loop.calls and 0 < loop.calls[-1][0]
        before = v.replay_pos
        loop.calls[-1][1]()
        assert v.replay_pos == before + 1
        latest = loop.calls[-1][2]
        v._stop_replay()
        assert latest.cancelled
    finally:
        if v.replay_active:
            v._stop_replay()


def test_replay_from_steps_uses_the_step_sequence(kernel_viewer):
    v = kernel_viewer
    v._activate_view("steps")
    v._apply_filter()
    full_steps = list(v.step_ids)
    assert len(full_steps) > 4
    v.step_cursor = len(full_steps) // 3
    start = v.step_ids[v.step_cursor]
    v._start_replay()
    try:
        assert v.replay_ids == full_steps
        assert v._replay_cutoff() == start
        assert all(i <= start for i in v.flow_ids)
    finally:
        if v.replay_active:
            v._stop_replay()


def test_object_origin_and_history(kernel_viewer):
    t = kernel_viewer.trace
    task1 = next(p for p in t.participants if p.label == "Task#1")
    assert kernel_viewer._origin(task1.id).startswith("created by Kernel.spawn")
    assert "Kernel.ready" in kernel_viewer._held_in(task1.id)
    timeline = dict((name, seq) for name, seq, _ in kernel_viewer._timelines(task1.id))
    assert timeline["state"][0] == "'ready'" and timeline["state"][-1] == "'done'"


def test_profile_self_times_add_up(kernel_viewer):
    total_self = sum(f.self_ns for f in kernel_viewer.profile.functions)
    assert total_self == kernel_viewer.span_ns
    assert any(f.name.startswith("coroutine.send") for f in kernel_viewer.profile.functions)


def test_suppress_from_viewer_hides_and_applies_to_settings(kernel_viewer):
    kernel_viewer.settings.add("Kernel.handle")
    kernel_viewer._apply_filter()
    assert kernel_viewer.hidden_nodes
    shown = {kernel_viewer.trace.nodes[kernel_viewer.trace.events[i].node].name
             for i in kernel_viewer.step_ids}
    assert "Kernel.handle" not in shown
    assert "Kernel.handle" in kernel_viewer.settings.suppress


def test_every_view_renders(kernel_viewer):
    v = kernel_viewer
    v._single_pane()
    for view in ("tree", "steps", "timeline", "profile", "objects"):
        v.view = view
        v._header(), v._footer(), v._left_pane(), v._right_pane()
    v.view = "flow"
    for collapse in (True, False):
        v.flow_collapse = collapse
        v._rebuild_flow()
        v._index_lanes()
        v._apply_filter()
        for cursor in range(0, len(v.flow_ids), 7):
            v.flow_cursor = cursor
            for lane in range(len(v.flow_lanes)):
                v.flow_lane = lane
                v._flow_diagram(), v._flow_message_pane(), v._flow_state_pane()
    v.view = "objects"
    for cursor in range(len(v.object_rows)):
        v.object_cursor = cursor
        v._left_pane(), v._right_pane()
    v.show_settings = True
    v._single_pane()
    v.show_settings, v.show_help = False, True
    v._single_pane()
