"""Flow readability: visibility status, waiting details and learning aids."""

from __future__ import annotations

import re

from prompt_toolkit.data_structures import Size
from prompt_toolkit.input import create_pipe_input

from conftest import needs_312

pytestmark = needs_312


def make_viewer(viewer, recorder, trace, input_, screen):
    return viewer.TraceViewer(trace, settings=recorder.TraceSettings(),
                              input=input_, output=screen)


def flow_view(viewer, recorder, trace, input_, screen):
    v = make_viewer(viewer, recorder, trace, input_, screen)
    v._activate_view("flow")
    v._apply_filter()
    return v


def test_flow_status_explains_rows_and_hidden_filters(record, kernel_ns, viewer,
                                                      recorder, screen):
    settings = dict(c_calls=True, lines=True, watchpoints=["task.state"])
    _, trace = record("Kernel().run(main())", kernel_ns, **settings)
    with create_pipe_input() as inp:
        v = flow_view(viewer, recorder, trace, inp, screen)
        text = "".join(text for _, text in v._flow_diagram())
    assert re.search(r"rows \d+/\d+", text)
    assert "changes" in text
    assert "hidden:" in text
    assert "trivial returns (r)" in text
    assert "non-change lines (s)" in text
    assert "▶ receiver" in text
    assert "▸" in text, "the selected row has a visible marker"


def test_flow_guide_has_a_flow_section(record, kernel_ns, viewer, recorder, screen):
    _, trace = record("Kernel().run(main())", kernel_ns)
    with create_pipe_input() as inp:
        v = flow_view(viewer, recorder, trace, inp, screen)
        text = "".join(text for line in v._help_lines() for _, text in line)
    assert "Flow at a glance" in text
    assert "h/l or [ ] lifeline" in text
    assert "▸ marks the selected row" in text
    assert "turn separator" in text
    assert "Replaying a trace" in text
    assert "P starts a replay" in text
    assert "Component map" in text
    assert "Press M in Flow" in text
    assert "left-to-right architecture map" in text
    assert "state/status" in text


def test_flow_map_aggregates_components_and_interactions(record, kernel_ns, viewer,
                                                         recorder, screen):
    _, trace = record("Kernel().run(main())", kernel_ns,
                      c_calls=True, watchpoints=["task.state"])
    with create_pipe_input() as inp:
        v = flow_view(viewer, recorder, trace, inp, screen)
        v.flow_map = True
        flow_map = viewer.build_flow_map(v.flow_lanes, v.flow_rows, v.flow_ids)
        text = "\n".join("".join(part for _, part in line)
                         for line in v._flow_map_lines())
        header = "".join(part for _, part in v._header())
        footer = "".join(part for _, part in v._footer())
    assert "Flow map" in text
    assert f"{len(flow_map.nodes)} components" in text
    assert f"{len(flow_map.edges)} links" in text
    assert "Kernel().run(main())" in text
    assert "→ 2c" in text
    assert "← 1t" in text
    assert "→ parent to child" in text
    assert "labels: c=call" in text
    assert "object" in text and "coroutine" in text
    assert "state at end" in text
    assert "state=done" in text
    assert "ready=deque([])" in text
    root_line = next(line for line in text.splitlines()
                     if "[▶ Kernel().run(main())]" in line)
    assert "[◉ Kernel" in root_line
    assert flow_map.tree and not flow_map.cross
    assert "map" in header
    assert "M sequence" in footer
    assert "h/l pan" in footer


def test_flow_map_state_follows_replay_position(record, kernel_ns, viewer,
                                                recorder, screen):
    _, trace = record("Kernel().run(main())", kernel_ns,
                      c_calls=True, watchpoints=["task.state"])
    with create_pipe_input() as inp:
        v = flow_view(viewer, recorder, trace, inp, screen)
        step = next(
            index for index in range(len(v.trace.events))
            if "state=running" in v._flow_map_states(index).values()
        )
        v.replay_active = True
        v.replay_ids = [step]
        v.replay_pos = 0
        v._apply_filter()
        text = "\n".join("".join(part for _, part in line)
                         for line in v._flow_map_lines())
    assert f"state at step {step + 1}" in text
    assert "state=running" in text


def test_flow_map_cycle_keeps_cross_links(viewer):
    lanes = [viewer.FlowLane(i, label, "object", i, i)
             for i, label in enumerate(("A", "B", "C"))]
    rows = [
        viewer.FlowRow(0, 0, 1, "call", "", False, False, 0, False),
        viewer.FlowRow(1, 1, 0, "return", "", True, False, 0, False),
        viewer.FlowRow(2, 1, 2, "call", "", False, False, 0, False),
        viewer.FlowRow(3, 2, 1, "return", "", True, False, 0, False),
        viewer.FlowRow(4, 2, 0, "call", "", False, False, 0, False),
        viewer.FlowRow(5, 0, 2, "return", "", True, False, 0, False),
    ]
    flow_map = viewer.build_flow_map(lanes, rows, range(len(rows)))
    text = "\n".join("".join(part for _, part in line)
                     for line in viewer.render_flow_map(flow_map, lanes, 100))
    assert len(flow_map.edges) == 3
    assert len(flow_map.tree) == 2
    assert len(flow_map.cross) == 1
    assert flow_map.total == 6
    assert "Cross-links" in text
    assert "↔" in text


def test_flow_map_key_toggles_on(record, kernel_ns, viewer, recorder, screen):
    _, trace = record("Kernel().run(main())", kernel_ns)
    with create_pipe_input() as inp:
        v = flow_view(viewer, recorder, trace, inp, screen)
        inp.send_text("Mq")
        v.app.run(handle_sigint=False)
    assert v.flow_map is True


def test_flow_map_key_toggles_back_to_sequence(record, kernel_ns, viewer,
                                                recorder, screen):
    _, trace = record("Kernel().run(main())", kernel_ns)
    with create_pipe_input() as inp:
        v = flow_view(viewer, recorder, trace, inp, screen)
        v.flow_map = True
        inp.send_text("Mq")
        v.app.run(handle_sigint=False)
    assert v.flow_map is False


def test_flow_map_scrolls_horizontally(record, kernel_ns, viewer, recorder,
                                       screen, monkeypatch):
    _, trace = record("Kernel().run(main())", kernel_ns)
    with create_pipe_input() as inp:
        v = flow_view(viewer, recorder, trace, inp, screen)
        monkeypatch.setattr(v, "_size", lambda: Size(rows=40, columns=80))
        inp.send_text("Mllq")
        v.app.run(handle_sigint=False)
    assert v.flow_map_left > 0


def test_flow_state_pane_names_what_a_suspended_lifeline_waits_for(
        record, kernel_ns, viewer, recorder, screen):
    _, trace = record("Kernel().run(main())", kernel_ns)
    with create_pipe_input() as inp:
        v = flow_view(viewer, recorder, trace, inp, screen)
        found = False
        for cursor, event_index in enumerate(v.flow_ids):
            event = trace.events[event_index]
            row = v.flow_rows[event_index]
            if row.kind != "yield" or row.src < 0 or event.value in ("", "None"):
                continue
            v.flow_cursor = cursor
            v.flow_lane = row.src
            text = "".join(text for _, text in v._flow_state_pane())
            if "waiting on" in text:
                assert "suspended" in text
                found = True
                break
        assert found, "the kernel trace should contain a suspended coroutine"


def test_flow_footer_mentions_lifeline_navigation(record, kernel_ns, viewer,
                                                  recorder, screen, monkeypatch):
    _, trace = record("Kernel().run(main())", kernel_ns)
    with create_pipe_input() as inp:
        v = flow_view(viewer, recorder, trace, inp, screen)
        monkeypatch.setattr(v, "_size", lambda: Size(rows=40, columns=80))
        footer = "".join(text for _, text in v._footer())
    assert "h/l or [ ]" in footer
    assert "? guide" in footer
    assert len(footer) <= 80
